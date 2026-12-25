import json
import gzip
import logging
from pyexpat import model
import random
from django.shortcuts import render
from django.http import HttpResponse
from django.http import JsonResponse
from django.core import serializers
from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.conf import settings
from django.db.utils import ConnectionHandler
import re
import boto3
from botocore.exceptions import NoCredentialsError
from django.http import JsonResponse
from django.core.files.storage import default_storage
import tempfile
from django.conf import settings
import os
import base64
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from django.db import connection, connections, router, transaction
from django.contrib.auth.hashers import check_password, make_password
import secrets
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif'}
ALLOWED_UPLOAD_EXTENSIONS = IMAGE_EXTENSIONS | {
    '.mp3', '.wav', '.m4a', '.ogg',
    '.pdf', '.doc', '.docx', '.txt', '.csv', '.xls', '.xlsx',
}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
THUMBNAIL_DIRNAME = 'thumbnails'
THUMBNAIL_MAX_SIZE = (480, 480)
THUMBNAIL_QUALITY = 80


def _server_error(context, exc):
    """Log the full exception server-side and return a safe generic error response."""
    logger.exception("Unhandled error in %s: %s", context, exc)
    return JsonResponse({"status": "failed", "message": "Internal server error"}, status=500)


def _get_auth_user(cursor, token):
    """Return (user_id, user_type) for a valid, non-expired token, or None."""
    if not token:
        return None
    cursor.execute(
        """
        SELECT ud.user_id, ud.user_type
        FROM song_book.auth_tokens atk
        JOIN song_book.user_details ud ON ud.user_id = atk.user_id
        WHERE atk.token = %s AND atk.expires_at > NOW();
        """,
        (token,),
    )
    return cursor.fetchone()


def _is_admin_user(auth_user):
    return bool(auth_user and auth_user[1] == 1)


def _with_base_url(url):
    """Ensure local /media/ URLs include PUBLIC_API_BASE_URL."""
    if not url:
        return ''
    url_str = str(url).strip()
    if url_str.startswith(('http://', 'https://')):
        return url_str
    if url_str.startswith('/'):
        return f"{settings.PUBLIC_API_BASE_URL}{url_str}"
    return url_str


def _strip_base_media_url(url):
    """Normalize a full or relative media URL down to '/media/...' if local."""
    if not url:
        return ''
    url_str = str(url).strip()
    if url_str.startswith('/media/'):
        return url_str
    base = settings.PUBLIC_API_BASE_URL
    if url_str.startswith(base + '/media/'):
        return url_str[len(base):]
    return ''


def _thumbnail_rel_url(image_url):
    """Map '/media/<dir>/<file>.<ext>' (or full local URL) to '/media/<dir>/thumbnails/<file>.webp'."""
    url_str = _strip_base_media_url(image_url)
    if not url_str:
        return ''
    rel_path = url_str[len('/media/'):]
    folder, filename = os.path.split(rel_path)
    stem, ext = os.path.splitext(filename)
    if not stem or ext.lower() not in IMAGE_EXTENSIONS:
        return ''
    if os.path.basename(folder) == THUMBNAIL_DIRNAME:
        return url_str
    thumb_rel = (
        os.path.join(folder, THUMBNAIL_DIRNAME, f'{stem}.webp')
        if folder
        else os.path.join(THUMBNAIL_DIRNAME, f'{stem}.webp')
    )
    return f'/media/{thumb_rel.replace(os.sep, "/")}'


def _create_thumbnail(file_path):
    """Create a resized WebP thumbnail inside a sibling thumbnails/ folder."""
    try:
        folder, filename = os.path.split(file_path)
        stem, ext = os.path.splitext(filename)
        if not stem or ext.lower() not in IMAGE_EXTENSIONS:
            return ''
        if os.path.basename(folder) == THUMBNAIL_DIRNAME:
            return ''
        thumb_dir = os.path.join(folder, THUMBNAIL_DIRNAME)
        os.makedirs(thumb_dir, exist_ok=True)
        thumb_path = os.path.join(thumb_dir, f'{stem}.webp')

        with Image.open(file_path) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ('RGBA', 'LA'):
                img = img.convert('RGBA')
            elif img.mode == 'P':
                img = img.convert('RGBA' if 'transparency' in img.info else 'RGB')
            elif img.mode != 'RGB':
                img = img.convert('RGB')
            img.thumbnail(THUMBNAIL_MAX_SIZE, Image.Resampling.LANCZOS)
            img.save(thumb_path, format='WEBP', quality=THUMBNAIL_QUALITY, method=4)
        return thumb_path
    except Exception as e:
        logger.warning("Error creating thumbnail for %s: %s", file_path, e)
        return ''


def _get_thumbnail_url(image_url):
    """Return full existing thumbnail URL for a local /media/ image, else original URL."""
    if not image_url:
        return ''
    url_str = str(image_url).strip()
    thumb_url = _thumbnail_rel_url(url_str)
    if not thumb_url:
        return _with_base_url(url_str)
    thumb_disk_path = os.path.join(settings.MEDIA_ROOT, thumb_url[len('/media/'):])
    if os.path.exists(thumb_disk_path):
        return _with_base_url(thumb_url)
    return _with_base_url(url_str)


def _get_db_thumbnail_url(image_url):
    """Return full existing thumbnail URL to store in DB, or None if not an image/missing."""
    thumb_url = _thumbnail_rel_url(image_url)
    if not thumb_url:
        return None
    thumb_disk_path = os.path.join(settings.MEDIA_ROOT, thumb_url[len('/media/'):])
    return _with_base_url(thumb_url) if os.path.exists(thumb_disk_path) else None

# def create_conn():
    # cursor = new_conn.cursor()
# Per-request connections are managed via django.db.connection

def _drain_request_body(request):
    """Consume unread request body so Gunicorn does not send TCP RST on close."""
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and not getattr(request, '_read_started', False):
        try:
            _ = request.body
        except Exception:
            pass


CACHE_TTL_DEFAULT = 300  # 5 minutes
CACHE_TTL_STATIC = 600   # 10 minutes


def _json_response_cached(request, cache_key, payload_fn, timeout=CACHE_TTL_DEFAULT):
    """Return cached raw or pre-compressed gzip JSON bytes for fast responses."""
    wants_gzip = 'gzip' in request.META.get('HTTP_ACCEPT_ENCODING', '').lower()
    gz_key = f'{cache_key}:gz'
    if wants_gzip:
        cached_gz = cache.get(gz_key)
        if cached_gz is not None:
            resp = HttpResponse(cached_gz, content_type='application/json')
            resp['Content-Encoding'] = 'gzip'
            resp['Content-Length'] = str(len(cached_gz))
            resp['Vary'] = 'Accept-Encoding'
            return resp
    else:
        cached = cache.get(cache_key)
        if cached is not None:
            resp = HttpResponse(cached, content_type='application/json')
            resp['Vary'] = 'Accept-Encoding'
            return resp

    payload = payload_fn()
    if payload.get('status') == 'success':
        raw = json.dumps(payload, cls=DjangoJSONEncoder).encode('utf-8')
        cache.set(cache_key, raw, timeout=timeout)
        if len(raw) >= 200:
            gz = gzip.compress(raw, compresslevel=6)
            cache.set(gz_key, gz, timeout=timeout)
            if wants_gzip and len(gz) < len(raw):
                resp = HttpResponse(gz, content_type='application/json')
                resp['Content-Encoding'] = 'gzip'
                resp['Content-Length'] = str(len(gz))
                resp['Vary'] = 'Accept-Encoding'
                return resp
        resp = HttpResponse(raw, content_type='application/json')
        resp['Vary'] = 'Accept-Encoding'
        return resp
    return JsonResponse(payload)


def _get_cache_version(name):
    key = f'ver:{name}'
    ver = cache.get(key)
    if ver is None:
        ver = secrets.token_hex(4)
        cache.set(key, ver, timeout=None)
    return ver


def _bump_cache_version(name):
    cache.set(f'ver:{name}', secrets.token_hex(4), timeout=None)


def _is_valid_token(cursor, token):
    """Return True iff token exists in auth_tokens and has not expired."""
    if not token:
        return False
    cursor.execute(
        "SELECT 1 FROM song_book.auth_tokens WHERE token = %s AND expires_at > NOW();",
        (token,),
    )
    return cursor.fetchone() is not None
    
def validate_user(request):
    try:
        body = json.loads(request.body)
        user_name = body.get('user_name')
        password = body.get('password')

        # ✅ Input validation
        if not user_name or not password:
            return JsonResponse({
                "message": "Username & Password required",
                "status": "failed"
            })

        # ✅ Use Django default DB
        with connection.cursor() as cursor:
            # ✅ Fetch user by username, verify PBKDF2 hash (or legacy AES-ECB and auto-upgrade)
            cursor.execute("""
                SELECT user_id, username, full_name, user_type, password
                FROM song_book.user_details
                WHERE username = %s
            """, [user_name])

            row = cursor.fetchone()
            valid_pw = False
            needs_upgrade = False
            if row:
                stored_pw = row[4] or ''
                if stored_pw.startswith(('pbkdf2_', 'argon2$', 'bcrypt', 'scrypt$')):
                    valid_pw = check_password(password, stored_pw)
                else:
                    valid_pw = (encrypt_aes(password) == stored_pw)
                    needs_upgrade = valid_pw

            if not row or not valid_pw:
                return JsonResponse({
                    "message": "Invalid credentials",
                    "status": "failed"
                })

            if needs_upgrade:
                cursor.execute(
                    "UPDATE song_book.user_details SET password = %s WHERE user_id = %s",
                    [make_password(password), row[0]],
                )

            user = {
                "user_id": row[0],
                "username": row[1],
                "full_name": row[2],
                "user_type": row[3]
            }

            # 🔐 Secure token
            token = secrets.token_hex(32)

            # ✅ Insert token safely
            cursor.execute("""
                INSERT INTO song_book.auth_tokens 
                (token, user_id, created_at, expires_at)
                VALUES (%s, %s, NOW(), NOW() + INTERVAL 24 HOUR)
            """, [token, user["user_id"]])

        return JsonResponse({
            "token": token,
            "user": user,
            "status": "success"
        })

    except ValueError:
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"}, status=400)
    except Exception as e:
        return _server_error('validate_user', e)
            
def validate_token(request):
    try:
        body = json.loads(request.body)
        token = body.get('token')

        if not token:
            return JsonResponse({
                "message": "Token required",
                "status": "failed"
            })

        with connection.cursor() as cursor:
            # ✅ SAFE QUERY + expiry check
            cursor.execute("""
                SELECT 
                    b.username, 
                    b.full_name, 
                    a.user_id,
                    a.created_at,
                    a.expires_at,
                    GROUP_CONCAT(
                        CASE 
                            WHEN b.user_type = 2 THEN ma.module_id 
                            ELSE m.id 
                        END
                        ORDER BY COALESCE(ma.module_id, m.id)
                    ) AS module_access
                FROM song_book.auth_tokens a
                JOIN song_book.user_details b 
                    ON a.user_id = b.user_id
                LEFT JOIN song_book.module_access ma 
                    ON a.user_id = ma.user_id 
                    AND b.user_type = 2
                LEFT JOIN song_book.modules m 
                    ON b.user_type != 2
                WHERE a.token = %s
                  AND a.expires_at > NOW()
                GROUP BY b.username, b.full_name, a.user_id, a.created_at, a.expires_at
            """, [token])

            row = cursor.fetchone()

        if not row:
            return JsonResponse({
                "message": "Invalid or expired token",
                "status": "failed"
            })

        user = {
            "username": row[0],
            "full_name": row[1],
            "user_id": row[2],
            "created_at": str(row[3]),
            "expires_at": str(row[4]),
            "module_access": row[5],
            "token": token
        }

        return JsonResponse({
            "data": user,
            "status": "success"
        })

    except ValueError:
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"}, status=400)
    except Exception as e:
        return _server_error('validate_token', e)
   
def set_image_casrol(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        title = body.get('title', '')
        image_file = body.get('file', '')
        file_name = body.get('file_name', '')
        status = body.get('status', '')
        detail = body.get('detail', '')
        type_ = body.get('type', '')

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Check mandatory fields
            if not (title and status and type_):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # Check if title already exists
            cursor.execute(
                "SELECT COUNT(*) AS count FROM song_book.dashboard_casrol WHERE title=%s AND type=%s;",
                (title, type_)
            )
            count_value = cursor.fetchone()[0]
            if count_value > 0:
                return JsonResponse({"message": "Title Already Exists", "status": "failed"})

            # Upload file and insert record
            image_url = upload_file(image_file, file_name, 'dashboard/casrol')
            thumbnail_url = _get_db_thumbnail_url(image_url)
            cursor.execute(
                "INSERT INTO song_book.dashboard_casrol (title, image, thumbnail_url, status, detail, type) "
                "VALUES (%s, %s, %s, %s, %s, %s);",
                (title, image_url, thumbnail_url, status, detail, type_)
            )

        cache.delete_many(['casrol:all', 'casrol:all:gz'])
        return JsonResponse({
            "message": "Uploaded Successfully",
            "status": "success",
            "image": image_url,
            "thumbnail_url": _get_thumbnail_url(image_url),
        })

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve)}, status=400)
    except Exception as e:
        return _server_error('set_image_casrol', e)
            
def set_events(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        title = body.get('title', '')
        image_file = body.get('file', '')
        file_name = body.get('file_name', '')
        status = body.get('status', '')
        detail = body.get('detail', '')
        event_start_date = body.get('event_start_date', '')
        event_end_date = body.get('event_end_date', '')

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Check mandatory fields
            if not (title and status and event_start_date and event_end_date):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # Check if event title already exists
            cursor.execute(
                "SELECT COUNT(*) AS count FROM song_book.events WHERE event_name=%s;",
                (title,)
            )
            count_value = cursor.fetchone()[0]
            if count_value > 0:
                return JsonResponse({"message": "Title Already Exists", "status": "failed"})

            # Upload file and insert record
            image_url = upload_file(image_file, file_name, 'dashboard/events')
            thumbnail_url = _get_db_thumbnail_url(image_url)
            cursor.execute(
                "INSERT INTO song_book.events (event_name, image, thumbnail_url, status, detail, event_start_date, event_end_date) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s);",
                (title, image_url, thumbnail_url, status, detail, event_start_date, event_end_date)
            )

        cache.delete_many(['events:all', 'events:all:gz'])
        return JsonResponse({
            "message": "Uploaded Successfully",
            "status": "success",
            "image": image_url,
            "thumbnail_url": _get_thumbnail_url(image_url),
        })

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve)}, status=400)
    except Exception as e:
        return _server_error('set_events', e)
    

def get_events(request):
    _drain_request_body(request)
    try:
        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.events")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]

            if len(value) > 0:
                for item in value:
                    item['thumbnail_url'] = _with_base_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else _get_thumbnail_url(item.get('image'))
                return {"data": value, "status": "success"}
            return {"message": "No Data Found", "status": "failed"}

        return _json_response_cached(request, 'events:all', build)
    except Exception as e:
        return _server_error('get_events', e)


def get_image_casrol(request):
    _drain_request_body(request)
    try:
        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.dashboard_casrol")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]

            if len(value) > 0:
                for item in value:
                    item['thumbnail_url'] = _with_base_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else _get_thumbnail_url(item.get('image'))
                return {"data": value, "status": "success"}
            return {"message": "No Data Found", "status": "failed"}

        return _json_response_cached(request, 'casrol:all', build)
    except Exception as e:
        return _server_error('get_image_casrol', e)
            
def create_user(request):
    try:
        # Parse the request body as JSON
        body = json.loads(request.body)
        
        # Extract fields from the request
        token = body.get('token', '')
        username = body.get('username', '')
        password = body.get('password', '')
        full_name = body.get('full_name', '')
        created_by = body.get('user_id', '')
        status = body.get('status', '')
        user_type = body.get('user_type', '')
        image = body.get('image', '')
        
        if token:
            with connection.cursor() as cursor:
                auth_user = _get_auth_user(cursor, token)
                if not auth_user:
                    return JsonResponse({"message": "Invalid Token", "status": "failed"}, status=401)
                if not _is_admin_user(auth_user):
                    return JsonResponse({"message": "Admin access required", "status": "failed"}, status=403)

                # All required fields are present
                if username and password and status and user_type and full_name:
                    hashed_password = make_password(password)

                    # Get the latest user_id for incrementing (assuming user_id follows a pattern)
                    cursor.execute("""SELECT * FROM song_book.user_details ORDER BY id DESC LIMIT 1;""")
                    desc = cursor.description
                    value = [dict(zip([col[0] for col in desc], row)) for row in cursor.fetchall()]

                    # Assuming you have an increment_alphanumeric function to generate a new user_id
                    user_id = increment_alphanumeric(value[0]['user_id']) if value else 'user001'

                    # Prepare SQL to insert new user details
                    cursor.execute("""
                        INSERT INTO song_book.user_details 
                        (user_id, username, password, full_name, created_date, created_by, status, user_type, image) 
                        VALUES (%s, %s, %s, %s, CURRENT_DATE, %s, %s, %s, %s);
                    """, (user_id, username, hashed_password, full_name, created_by, status, user_type, image))

                    return JsonResponse({"message": "User Created Successfully", "status": "success"})
                else:
                    return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})
        else:
            return JsonResponse({"message": "Token is required", "status": "failed"})
    except Exception as e:
        return _server_error('create_user', e)     
            
def add_employee(request):
    try:
        body = json.loads(request.body)

        token = body.get('token', '')
        reg_id = body.get('reg_id', '')
        name = body.get('name', '')
        designation = body.get('designation', '')
        status = body.get('status', 0)

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with transaction.atomic():
            with connection.cursor() as cursor:
                # ✅ Validate token
                cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
                if not cursor.fetchall():
                    return JsonResponse({"message": "Please Login", "status": "failed"})

                # ✅ Mandatory fields
                if not (reg_id and name and designation):
                    return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

                # ✅ File uploads
                def upload_if_exists(file, file_name):
                    return upload_file(file, file_name, 'staff/employee') if file else ''

                image_url = upload_if_exists(body.get('image'), body.get('image_name'))
                spouse_image_url = upload_if_exists(body.get('spouse_image'), body.get('spouse_image_name'))
                signature_url = upload_if_exists(body.get('signature'), body.get('signature_name'))
                family_image_url = upload_if_exists(body.get('family_image'), body.get('family_image_name'))

                # ✅ Insert employee
                insert_query = """
                INSERT INTO song_book.employee (
                    reg_id, name, adhar, designation, email, education_qualification,
                    field_name, date_of_birth, address, people_group, language_speak,
                    language_write, date_of_joining, contact_no, martial_status, spouse_name,
                    date_of_marriage, spouse_occupation, father_name, mother_name,
                    spouse_adhar, mut_member, mut_id, bank_name, account_name,
                    account_number, ifsc, micr, spouse_image, signature, image,
                    status, family_image, comment, branch, gender, blood_group,
                    thumbnail_url, spouse_image_thumbnail, signature_thumbnail, family_image_thumbnail
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                );
                """

                cursor.execute(insert_query, (
                    reg_id,
                    name,
                    body.get('adhar'),
                    designation,
                    body.get('email'),
                    body.get('education_qualification'),
                    body.get('field_name'),
                    body.get('date_of_birth'),
                    body.get('address'),
                    body.get('people_group'),
                    body.get('language_speak'),
                    body.get('language_write'),
                    body.get('date_of_joining'),
                    body.get('contact_no'),
                    body.get('martial_status'),
                    body.get('spouse_name'),
                    body.get('date_of_marriage'),
                    body.get('spouse_occupation'),
                    body.get('father_name'),
                    body.get('mother_name'),
                    body.get('spouse_adhar'),
                    body.get('mut_member', 0),
                    body.get('mut_id'),
                    body.get('bank_name'),
                    body.get('account_name'),
                    body.get('account_number'),
                    body.get('ifsc'),
                    body.get('micr'),
                    spouse_image_url,
                    signature_url,
                    image_url,
                    status,
                    family_image_url,
                    body.get('comment'),
                    body.get('branch'),
                    body.get('gender'),
                    body.get('blood_group'),
                    _get_db_thumbnail_url(image_url),
                    _get_db_thumbnail_url(spouse_image_url),
                    _get_db_thumbnail_url(signature_url),
                    _get_db_thumbnail_url(family_image_url),
                ))

                # ✅ Get inserted ID
                cursor.execute("SELECT LAST_INSERT_ID();")
                emp_id = cursor.fetchone()[0]

                # ✅ Handle children
                children = body.get('children', [])
                cursor.execute("DELETE FROM song_book.employee_children WHERE emp_id=%s;", (emp_id,))

                for child in children:
                    cursor.execute("""
                        INSERT INTO song_book.employee_children
                        (child_name, dob, gender, education, marital_status, emp_id, status)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """, (
                        child.get('child_name'),
                        child.get('dob') or None,
                        child.get('gender') or None,
                        child.get('education') or None,
                        child.get('marital_status') or None,
                        emp_id,
                        status
                    ))

        cache.delete_many(['employees:all', 'employees:all:gz'])
        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve)}, status=400)
    except Exception as e:
        return _server_error('add_employee', e)
            
def update_employee(request):
    try:
        body = json.loads(request.body)

        token = body.get('token', '')
        emp_id = body.get('id', '')
        reg_id = body.get('reg_id', '')
        name = body.get('name', '')
        designation = body.get('designation', '')
        status = body.get('status', 0)

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with transaction.atomic():
            with connection.cursor() as cursor:
                # ✅ Validate token
                cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
                if not cursor.fetchall():
                    return JsonResponse({"message": "Please Login", "status": "failed"})

                # ✅ Mandatory fields
                if not (emp_id and reg_id and name and designation):
                    return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

                # ✅ Upload only if new file provided
                def upload_if_exists(file, file_name, existing):
                    return upload_file(file, file_name, 'staff/employee') if file_name else existing

                image = upload_if_exists(body.get('image'), body.get('image_name'), body.get('image'))
                spouse_image = upload_if_exists(body.get('spouse_image'), body.get('spouse_image_name'), body.get('spouse_image'))
                signature = upload_if_exists(body.get('signature'), body.get('signature_name'), body.get('signature'))
                family_image = upload_if_exists(body.get('family_image'), body.get('family_image_name'), body.get('family_image'))

                # ✅ Update employee
                update_query = """
                UPDATE song_book.employee SET
                    name=%s, adhar=%s, designation=%s, email=%s,
                    education_qualification=%s, field_name=%s, date_of_birth=%s,
                    address=%s, people_group=%s, language_speak=%s, language_write=%s,
                    date_of_joining=%s, contact_no=%s, martial_status=%s,
                    spouse_name=%s, date_of_marriage=%s, spouse_occupation=%s,
                    father_name=%s, mother_name=%s, spouse_adhar=%s,
                    mut_member=%s, mut_id=%s, bank_name=%s, account_name=%s,
                    account_number=%s, ifsc=%s, micr=%s,
                    spouse_image=%s, signature=%s, image=%s,
                    status=%s, family_image=%s, comment=%s,
                    branch=%s, gender=%s, reg_id=%s, blood_group=%s,
                    thumbnail_url=%s, spouse_image_thumbnail=%s,
                    signature_thumbnail=%s, family_image_thumbnail=%s
                WHERE id=%s;
                """

                cursor.execute(update_query, (
                    name,
                    body.get('adhar'),
                    designation,
                    body.get('email'),
                    body.get('education_qualification'),
                    body.get('field_name'),
                    body.get('date_of_birth'),
                    body.get('address'),
                    body.get('people_group'),
                    body.get('language_speak'),
                    body.get('language_write'),
                    body.get('date_of_joining'),
                    body.get('contact_no'),
                    body.get('martial_status'),
                    body.get('spouse_name'),
                    body.get('date_of_marriage'),
                    body.get('spouse_occupation'),
                    body.get('father_name'),
                    body.get('mother_name'),
                    body.get('spouse_adhar'),
                    body.get('mut_member', 0),
                    body.get('mut_id'),
                    body.get('bank_name'),
                    body.get('account_name'),
                    body.get('account_number'),
                    body.get('ifsc'),
                    body.get('micr'),
                    spouse_image,
                    signature,
                    image,
                    status,
                    family_image,
                    body.get('comment'),
                    body.get('branch'),
                    body.get('gender'),
                    reg_id,
                    body.get('blood_group'),
                    _get_db_thumbnail_url(image),
                    _get_db_thumbnail_url(spouse_image),
                    _get_db_thumbnail_url(signature),
                    _get_db_thumbnail_url(family_image),
                    emp_id
                ))

                # ✅ Update children
                cursor.execute("DELETE FROM song_book.employee_children WHERE emp_id=%s;", (emp_id,))
                children = body.get('children', [])

                for child in children:
                    cursor.execute("""
                        INSERT INTO song_book.employee_children
                        (child_name, dob, gender, education, marital_status, emp_id, status)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """, (
                        child.get('child_name'),
                        child.get('dob') or None,
                        child.get('gender') or None,
                        child.get('education') or None,
                        child.get('marital_status') or None,
                        emp_id,
                        status
                    ))

        cache.delete_many(['employees:all', 'employees:all:gz'])
        return JsonResponse({"message": "Updated Successfully", "status": "success"})

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve)}, status=400)
    except Exception as e:
        return _server_error('update_employee', e) 
            
def add_branch(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        branch_name = body.get('branch_name', '')
        status = body.get('status', 0)

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # ✅ Validate token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            auth_values = cursor.fetchall()
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # ✅ Mandatory fields
            if not (branch_name and status is not None):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # ✅ Check if branch already exists
            cursor.execute(
                "SELECT COUNT(*) FROM song_book.branch WHERE branch_name=%s;",
                (branch_name,)
            )
            if cursor.fetchone()[0] > 0:
                return JsonResponse({"message": "Branch Name Already Exists", "status": "failed"})

            # ✅ Insert branch
            cursor.execute(
                "INSERT INTO song_book.branch (branch_name, status) VALUES (%s, %s);",
                (branch_name, status)
            )

        cache.delete_many(['branch:all', 'branch:all:gz', 'employees:all', 'employees:all:gz'])
        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return _server_error('add_branch', e)
    
def add_mission_field(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        field_name = body.get('field_name', '')
        branch_id = body.get('branch_id', '')
        status = body.get('status', 0)

        if not token:
            return JsonResponse({"message": "Login required", "status": "failed"})

        with connection.cursor() as cursor:
            # ✅ Validate token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            if not cursor.fetchall():
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # ✅ Mandatory fields
            if not (field_name and branch_id and status is not None):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # ✅ Check duplicate
            cursor.execute(
                "SELECT COUNT(*) FROM song_book.mission_field WHERE field_name=%s AND branch_id=%s;",
                (field_name, branch_id)
            )
            if cursor.fetchone()[0] > 0:
                return JsonResponse({"message": "Field Already Exists", "status": "failed"})

            # ✅ Insert data
            cursor.execute(
                "INSERT INTO song_book.mission_field (field_name, status, branch_id) VALUES (%s, %s, %s);",
                (field_name, status, branch_id)
            )

        _bump_cache_version('fields')
        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return _server_error('add_mission_field', e)
    
def add_field_report(request):
    try:
        body = json.loads(request.body)

        token = body.get('token', '')
        employee_id = body.get('employee_id', '')
        year = body.get('year', '')
        month = body.get('month', '')
        status = body.get('status', 0)

        testimony = body.get('testimony', '')
        prayer_request = body.get('prayer_request', '')
        obstacles = body.get('obstacles', '')
        new_followers = body.get('new_followers', '')
        testimony_font = body.get('testimony_font', '')
        prayer_request_font = body.get('prayer_request_font', '')
        obstacle_font = body.get('obstacle_font', '')

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # ✅ Validate token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            if not cursor.fetchall():
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # ✅ Mandatory fields
            if not (employee_id and year and month and status is not None):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # ✅ Check duplicate report
            cursor.execute(
                "SELECT COUNT(*) FROM song_book.field_report WHERE employee_id=%s AND year=%s AND month=%s;",
                (employee_id, year, month)
            )
            if cursor.fetchone()[0] > 0:
                return JsonResponse({"message": "Field Report Already Exists", "status": "failed"})

            # ✅ Insert report
            cursor.execute("""
                INSERT INTO song_book.field_report
                (employee_id, status, year, month, testimony, prayer_request, obstacles, new_followers,
                 testimony_font, prayer_request_font, obstacle_font)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
            """, (
                employee_id,
                status,
                year,
                month,
                testimony,
                prayer_request,
                obstacles,
                new_followers,
                testimony_font,
                prayer_request_font,
                obstacle_font
            ))

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return _server_error('add_field_report', e)
    
def add_designation(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        designation = body.get('designation', '')
        status = body.get('status', 0)

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # ✅ Validate token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            if not cursor.fetchall():
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # ✅ Mandatory fields
            if not (designation and status is not None):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # ✅ Check duplicate
            cursor.execute(
                "SELECT COUNT(*) FROM song_book.designation WHERE designation_name=%s;",
                (designation,)
            )
            if cursor.fetchone()[0] > 0:
                return JsonResponse({"message": "Field Already Exists", "status": "failed"})

            # ✅ Insert designation
            cursor.execute(
                "INSERT INTO song_book.designation (designation_name, status) VALUES (%s, %s);",
                (designation, status)
            )

        cache.delete_many(['designation:all', 'designation:all:gz', 'employees:all', 'employees:all:gz'])
        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return _server_error('add_designation', e)

def get_latest_employee_id(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        with connection.cursor() as cursor:
            # ✅ Validate token (SAFE)
            cursor.execute(
                "SELECT 1 FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();",
                (token,)
            )
            if not cursor.fetchone():
                return JsonResponse({"message": "Invalid User", "status": "failed"})

            # ✅ Get latest reg_id
            cursor.execute("SELECT MAX(reg_id) FROM song_book.employee;")
            result = cursor.fetchone()[0]

        if result:
            match = re.search(r'(\d+)$', result)
            if match:
                numeric_part = match.group(1)
                prefix = result[:-len(numeric_part)]

                new_numeric_part = int(numeric_part) + 1
                new_id = prefix + str(new_numeric_part).zfill(len(numeric_part))

                return JsonResponse({"data": new_id, "status": "success"})
            else:
                return JsonResponse({"data": "001", "status": "success"})
        else:
            return JsonResponse({"data": "001", "status": "success"})

    except Exception as e:
        return _server_error('get_latest_employee_id', e) 
    
def get_latest_song_no(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        with connection.cursor() as cursor:
            # ✅ Validate token (SAFE)
            cursor.execute(
                "SELECT 1 FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();",
                (token,)
            )
            if not cursor.fetchone():
                return JsonResponse({"message": "Invalid User", "status": "failed"})

            # ✅ Get latest serial number
            cursor.execute("SELECT MAX(serial_no) FROM song_book.song;")
            result = cursor.fetchone()[0]

        if result is not None:
            new_serial = int(result) + 1
            return JsonResponse({"data": new_serial, "status": "success"})
        else:
            return JsonResponse({"data": 1, "status": "success"})  # start from 1

    except Exception as e:
        return _server_error('get_latest_song_no', e)  
    
def get_field_report(request):
    try:
        body = json.loads(request.body)

        token = body.get('token', '')
        employee_id = body.get('employee_id', '')
        year = body.get('year', '')
        month = body.get('month', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        with connection.cursor() as cursor:
            # ✅ Validate token
            cursor.execute(
                "SELECT 1 FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();",
                (token,)
            )
            if not cursor.fetchone():
                return JsonResponse({"message": "Invalid User", "status": "failed"})

            # ✅ Build dynamic conditions safely
            conditions = ["fr.status = 1"]
            params = []

            if employee_id:
                conditions.append("fr.employee_id = %s")
                params.append(employee_id)

            if month:
                conditions.append("fr.month = %s")
                params.append(month)

            if year:
                conditions.append("fr.year = %s")
                params.append(year)

            where_clause = " AND ".join(conditions)

            # ✅ Final query
            query = f"""
                SELECT 
                    fr.*,
                    des.designation_name,
                    br.branch_name,
                    mis.field_name,
                    emp.name,
                    emp.gender,
                    emp.email,
                    emp.date_of_birth,
                    emp.address,
                    emp.contact_no,
                    emp.date_of_joining,
                    emp.martial_status,
                    emp.spouse_name,
                    emp.father_name,
                    emp.reg_id,
                    yr.year AS year_name
                FROM song_book.field_report fr
                JOIN song_book.employee emp ON emp.id = fr.employee_id
                JOIN song_book.designation des ON emp.designation = des.id
                JOIN song_book.year yr ON fr.year = yr.id
                LEFT JOIN song_book.branch br ON emp.branch = br.id
                LEFT JOIN song_book.mission_field mis ON emp.field_name = mis.id
                WHERE {where_clause}
            """

            cursor.execute(query, params)

            columns = [col[0] for col in cursor.description]
            data = [dict(zip(columns, row)) for row in cursor.fetchall()]

        return JsonResponse({"data": data, "status": "success"})

    except Exception as e:
        return _server_error('get_field_report', e)
    
def save_module_access(request):
    try:
        body = json.loads(request.body)

        token = body.get('token', '')
        user_id = body.get('user_id', '')
        module_ids = body.get('module_id', [])
        status = body.get('status', 1)

        # ✅ Validate input
        if not (token and user_id):
            return JsonResponse({"status": "failed", "message": "Mandatory Fields Required"})

        with transaction.atomic():
            with connection.cursor() as cursor:
                auth_user = _get_auth_user(cursor, token)
                if not auth_user:
                    return JsonResponse({"message": "Invalid User", "status": "failed"}, status=401)
                if not _is_admin_user(auth_user):
                    return JsonResponse({"message": "Admin access required", "status": "failed"}, status=403)

                # Delete existing access
                cursor.execute(
                    "DELETE FROM song_book.module_access WHERE user_id=%s;",
                    (user_id,)
                )

                # ✅ Insert new module access
                if module_ids and isinstance(module_ids, list):
                    insert_query = """
                        INSERT INTO song_book.module_access (user_id, module_id, status)
                        VALUES (%s, %s, %s);
                    """

                    data_to_insert = [
                        (user_id, module_id, status)
                        for module_id in module_ids
                    ]

                    cursor.executemany(insert_query, data_to_insert)

        return JsonResponse({"message": "Module Access Saved", "status": "success"})

    except Exception as e:
        return _server_error('save_module_access', e)
    
def get_users(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Mandatory Fields Required"})

        with connection.cursor() as cursor:
            auth_user = _get_auth_user(cursor, token)
            if not auth_user:
                return JsonResponse({"message": "Invalid User", "status": "failed"}, status=401)
            if not _is_admin_user(auth_user):
                return JsonResponse({"message": "Admin access required", "status": "failed"}, status=403)

            # Fetch users (excluding admin id=1)
            cursor.execute(
                "SELECT user_id, username, full_name, user_type FROM song_book.user_details WHERE id != %s;",
                (1,)
            )
            users = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]

        return JsonResponse({"data": users, "status": "success"})

    except Exception as e:
        return _server_error('get_users', e)
    
def get_module_access(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        with connection.cursor() as cursor:
            # ✅ Validate token + get user_id & user_type
            user = _get_auth_user(cursor, token)

            if not user:
                return JsonResponse({"status": "failed", "message": "Invalid User"}, status=401)

            user_id, user_type = user

            # ✅ If admin (user_type = 1) → get all modules
            if user_type == 1:
                cursor.execute("""
                    SELECT id, module_name, path
                    FROM song_book.modules;
                """)
            else:
                # ✅ Normal user → only assigned modules
                cursor.execute("""
                    SELECT m.id, m.module_name, m.path
                    FROM song_book.modules m
                    JOIN song_book.module_access ma ON ma.module_id = m.id
                    WHERE ma.user_id = %s;
                """, (user_id,))

            # ✅ Format result
            columns = [col[0] for col in cursor.description]
            data = [dict(zip(columns, row)) for row in cursor.fetchall()]

        return JsonResponse({"data": data, "status": "success"})

    except Exception as e:
        return _server_error('get_module_access', e) 
    
def get_all_module_access(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        user_id = body.get('user_id', '')

        if not token or not user_id:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        with connection.cursor() as cursor:
            auth_user = _get_auth_user(cursor, token)
            if not auth_user:
                return JsonResponse({"status": "failed", "message": "Please Login"}, status=401)
            if not _is_admin_user(auth_user) and str(auth_user[0]) != str(user_id):
                return JsonResponse({"status": "failed", "message": "Admin access required"}, status=403)

            # Fetch modules with access
            cursor.execute("""
                SELECT 
                    m.id, 
                    m.module_name,
                    m.path,
                    CASE 
                        WHEN ud.user_type = 1 THEN 1
                        WHEN ud.user_type = 2 AND EXISTS (
                            SELECT 1 
                            FROM song_book.module_access ma 
                            WHERE ma.user_id = ud.user_id 
                            AND ma.module_id = m.id
                        ) THEN 1
                        ELSE 2
                    END AS access_status
                FROM song_book.modules m
                CROSS JOIN song_book.user_details ud
                WHERE ud.user_id = %s;
            """, [user_id])

            columns = [col[0] for col in cursor.description]
            modules = [dict(zip(columns, row)) for row in cursor.fetchall()]

        return JsonResponse({"data": modules, "status": "success"})

    except Exception as e:
        return _server_error('get_all_module_access', e)
    
def get_employees(request):
    try:
        body = json.loads(request.body) if request.body else {}
        token = body.get('token', '')
        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"}, status=401)
        with connection.cursor() as cursor:
            if not _is_valid_token(cursor, token):
                return JsonResponse({"status": "failed", "message": "Invalid or expired token"}, status=401)

        def build():
            with connection.cursor() as cursor:
                cursor.execute("""SELECT emp.*,branch.branch_name,desig.designation_name FROM song_book.employee emp
left join song_book.branch branch on emp.branch=branch.id
left join song_book.designation desig on emp.designation=desig.id""")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]

                cursor.execute("SELECT * FROM song_book.employee_children")
                children_desc = cursor.description
                children_by_emp = {}
                for child_row in cursor.fetchall():
                    child = dict(zip([col[0] for col in children_desc], child_row))
                    children_by_emp.setdefault(child['emp_id'], []).append(child)

                for val in value:
                    val['thumbnail_url'] = _with_base_url(val.get('thumbnail_url')) if val.get('thumbnail_url') else _get_thumbnail_url(val.get('image'))
                    val['image_thumbnail'] = val['thumbnail_url']
                    val['spouse_image_thumbnail'] = _with_base_url(val.get('spouse_image_thumbnail')) if val.get('spouse_image_thumbnail') else _get_thumbnail_url(val.get('spouse_image'))
                    val['signature_thumbnail'] = _with_base_url(val.get('signature_thumbnail')) if val.get('signature_thumbnail') else _get_thumbnail_url(val.get('signature'))
                    val['family_image_thumbnail'] = _with_base_url(val.get('family_image_thumbnail')) if val.get('family_image_thumbnail') else _get_thumbnail_url(val.get('family_image'))
                    val['children'] = children_by_emp.get(val['id'], [])
            return {"data": value, "status": "success"}

        return _json_response_cached(request, 'employees:all', build)
    except Exception as e:
        return _server_error('get_employees', e)


def get_branch(request):
    _drain_request_body(request)
    try:
        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.branch")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            return {"data": value, "status": "success"}

        return _json_response_cached(request, 'branch:all', build, timeout=CACHE_TTL_STATIC)
    except Exception as e:
        return _server_error('get_branch', e)


def get_designation(request):
    _drain_request_body(request)
    try:
        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.designation")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            return {"data": value, "status": "success"}

        return _json_response_cached(request, 'designation:all', build, timeout=CACHE_TTL_STATIC)
    except Exception as e:
        return _server_error('get_designation', e)


def get_year(request):
    _drain_request_body(request)
    try:
        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.year;")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            return {"data": value, "status": "success"}

        return _json_response_cached(request, 'year:all', build, timeout=CACHE_TTL_STATIC)
    except Exception as e:
        return _server_error('get_year', e)


def get_fields(request):
    try:
        body = json.loads(request.body) if request.body else {}
        branch_id = body.get('branch_id', '')
        branch_key = 'all' if branch_id in (None, '') else str(branch_id)
        cache_key = f"fields:{_get_cache_version('fields')}:{branch_key}"

        def build():
            with connection.cursor() as cursor:
                if branch_id not in (None, ''):
                    cursor.execute("SELECT * FROM song_book.mission_field WHERE branch_id = %s", [branch_id])
                else:
                    cursor.execute("SELECT * FROM song_book.mission_field")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            return {"data": value, "status": "success"}

        return _json_response_cached(request, cache_key, build, timeout=CACHE_TTL_STATIC)
    except ValueError:
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"})
    except Exception as e:
        return _server_error('get_fields', e)


        
def increment_alphanumeric(string):
    match = re.match(r"([a-zA-Z]+)(\d+)$", string)
    
    if match:
        letters = match.group(1)
        number = int(match.group(2))
        
        # Increment the number by 1
        incremented_number = number + 1
        
        return f"{letters}{incremented_number}"
    else:
        return False

def _make_full_url(request, url):
    if not url:
        return ''
    url_str = str(url).strip()
    if url_str.startswith(('http://', 'https://')):
        return url_str
    full_url = request.build_absolute_uri(url_str)
    forwarded_proto = request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip().lower()
    if forwarded_proto == 'https' and full_url.startswith('http://'):
        full_url = 'https://' + full_url[len('http://'):]
    return full_url


def _save_song_audio(request, audio_data, serial_no='', audio_name=''):
    if not audio_data:
        return ''
    audio_str = str(audio_data).strip()
    if not audio_str:
        return ''
    if audio_str.startswith(('http://', 'https://')):
        return audio_str
    if audio_str.startswith('/media/'):
        return _make_full_url(request, audio_str)
    # Strip optional data URI prefix (e.g. "data:audio/mpeg;base64,...")
    if audio_str.startswith('data:') and ',' in audio_str:
        audio_str = audio_str.split(',', 1)[1]
    if audio_name:
        file_name = os.path.basename(str(audio_name).strip())
        if not file_name.lower().endswith('.mp3'):
            file_name = f"{file_name}.mp3"
    else:
        safe_serial = re.sub(r'[^a-zA-Z0-9_-]', '', str(serial_no)) or 'track'
        file_name = f"song_{safe_serial}_{secrets.token_hex(4)}.mp3"
    relative_url = upload_file(audio_str, file_name, 'songs/audio')
    return _make_full_url(request, relative_url)


def _save_song_image(image_data, serial_no='', image_name=''):
    """Save a base64 song image (or keep URL/media path) and return (image_url, thumbnail_url_or_None)."""
    if not image_data:
        return '', None
    img_str = str(image_data).strip()
    if not img_str:
        return '', None
    if img_str.startswith(('http://', 'https://')):
        return img_str, None
    if img_str.startswith('/media/'):
        return img_str, _get_db_thumbnail_url(img_str)

    ext = '.jpg'
    if img_str.startswith('data:') and ',' in img_str:
        header, img_str = img_str.split(',', 1)
        mime_match = re.match(r'^data:image/([a-zA-Z0-9+.-]+);base64$', header.strip(), re.I)
        if mime_match:
            subtype = mime_match.group(1).lower()
            ext_map = {'jpeg': '.jpg', 'jpg': '.jpg', 'png': '.png', 'webp': '.webp', 'bmp': '.bmp', 'gif': '.gif'}
            ext = ext_map.get(subtype, '.jpg')

    if image_name:
        file_name = os.path.basename(str(image_name).strip())
        stem, existing_ext = os.path.splitext(file_name)
        if existing_ext.lower() not in IMAGE_EXTENSIONS:
            file_name = f"{stem or file_name}{ext}"
    else:
        safe_serial = re.sub(r'[^a-zA-Z0-9_-]', '', str(serial_no)) or 'song'
        file_name = f"song_{safe_serial}_{secrets.token_hex(4)}{ext}"

    relative_url = upload_file(img_str, file_name, 'songs/images')
    return relative_url, _get_db_thumbnail_url(relative_url)


def get_songs(request):
    if request.method == 'OPTIONS':
        return HttpResponse(status=204)
    _drain_request_body(request)
    try:
        forwarded_proto = request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip().lower()
        origin = f"{forwarded_proto or request.scheme}://{request.get_host()}"
        cache_key = f"songs:{_get_cache_version('songs')}:{origin}"

        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.song")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            for item in value:
                audio_url = item.get('audio_url') or ''
                item['audio_url'] = _make_full_url(request, audio_url) if audio_url.startswith('/media/') else audio_url
                item['thumbnail_url'] = _with_base_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else _get_thumbnail_url(item.get('image'))
            return {"data": value, "status": "success"}

        return _json_response_cached(request, cache_key, build)
    except Exception as e:
        return _server_error('get_songs', e)

def get_songs_list(request):
    """Lightweight song list without full lyrics text for faster initial loads."""
    if request.method == 'OPTIONS':
        return HttpResponse(status=204)
    _drain_request_body(request)
    try:
        forwarded_proto = request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip().lower()
        origin = f"{forwarded_proto or request.scheme}://{request.get_host()}"
        cache_key = f"songs_list:{_get_cache_version('songs')}:{origin}"

        def build():
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT id, name, serial_no, artist, album, language,
                           image, thumbnail_url, video_url, audio_url, `index`
                    FROM song_book.song
                    ORDER BY serial_no ASC
                """)
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            for item in value:
                audio_url = item.get('audio_url') or ''
                item['audio_url'] = _make_full_url(request, audio_url) if audio_url.startswith('/media/') else audio_url
                item['thumbnail_url'] = _with_base_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else _get_thumbnail_url(item.get('image'))
            return {"data": value, "status": "success"}

        return _json_response_cached(request, cache_key, build)
    except Exception as e:
        return _server_error('get_songs_list', e)


def get_song_detail(request):
    """Return a single song record including full lyrics."""
    if request.method == 'OPTIONS':
        return HttpResponse(status=204)
    try:
        if request.method == 'GET':
            song_id = request.GET.get('id')
        else:
            body = json.loads(request.body) if request.body else {}
            song_id = body.get('id')
        if song_id in (None, ''):
            return JsonResponse({"status": "failed", "message": "ID NOT FOUND"})

        forwarded_proto = request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip().lower()
        origin = f"{forwarded_proto or request.scheme}://{request.get_host()}"
        cache_key = f"song_detail:{_get_cache_version('songs')}:{origin}:{song_id}"

        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.song WHERE id = %s", [song_id])
                row = cursor.fetchone()
                if not row:
                    return {"status": "failed", "message": "Song Not Found"}
                item = dict(zip([col[0] for col in cursor.description], row))
            audio_url = item.get('audio_url') or ''
            item['audio_url'] = _make_full_url(request, audio_url) if audio_url.startswith('/media/') else audio_url
            item['thumbnail_url'] = _with_base_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else _get_thumbnail_url(item.get('image'))
            return {"data": item, "status": "success"}

        return _json_response_cached(request, cache_key, build)
    except ValueError:
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"})
    except Exception as e:
        return _server_error('get_song_detail', e)


def add_song(request):
    try:
        req = json.loads(request.body)
        token = req.get('token', '')
        with connection.cursor() as cursor:
            if not _is_valid_token(cursor, token):
                return JsonResponse({"status": "failed", "message": "Please Login"}, status=401)
        album = req.get('album') or ''
        artist = req.get('artist') or ''
        image_data = req.get('image') or ''
        image_name = req.get('image_name') or ''
        language = req.get('language') or ''
        name = req.get('name') or ''
        serial_no = req.get('serial_no')
        song = req.get('song') or ''
        video_url = req.get('video_url') or ''
        audio_data = req.get('audio_url') or ''
        audio_name = req.get('audio_name') or ''

        if name == '':
            return JsonResponse({"status": "failed", "message": "Please Enter Song Name"})
        if serial_no in (None, ''):
            return JsonResponse({"status": "failed", "message": "Please Enter Song No."})
        if song == '':
            return JsonResponse({"status": "failed", "message": "Please Enter Song Lyrics"})

        image, thumbnail_url = _save_song_image(image_data, serial_no, image_name)
        audio_url = _save_song_audio(request, audio_data, serial_no, audio_name)

        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO song_book.song
                (album, artist, image, thumbnail_url, language, name, serial_no, song, video_url, audio_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [album, artist, image, thumbnail_url, language, name, serial_no, song, video_url, audio_url],
            )

        _bump_cache_version('songs')
        return JsonResponse({
            "status": "success",
            "image": image,
            "thumbnail_url": thumbnail_url or _with_base_url(image),
        })

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve) or "BAD REQUEST"}, status=400)
    except Exception as e:
        return _server_error('add_song', e)


def update_song(request):
    try:
        req = json.loads(request.body)
        token = req.get('token', '')
        with connection.cursor() as cursor:
            if not _is_valid_token(cursor, token):
                return JsonResponse({"status": "failed", "message": "Please Login"}, status=401)
        song_id = req.get('id')
        album = req.get('album') or ''
        artist = req.get('artist') or ''
        image_data = req.get('image') or ''
        image_name = req.get('image_name') or ''
        language = req.get('language') or ''
        name = req.get('name') or ''
        serial_no = req.get('serial_no')
        song = req.get('song') or ''
        video_url = req.get('video_url') or ''
        has_audio = 'audio_url' in req
        audio_name = req.get('audio_name') or ''

        if song_id in (None, ''):
            return JsonResponse({"status": "failed", "message": "ID NOT FOUND"})
        if name == '':
            return JsonResponse({"status": "failed", "message": "Please Enter Song Name"})
        if serial_no in (None, ''):
            return JsonResponse({"status": "failed", "message": "Please Enter Song No."})
        if song == '':
            return JsonResponse({"status": "failed", "message": "Please Enter Song Lyrics"})

        image, thumbnail_url = _save_song_image(image_data, serial_no, image_name)

        with connection.cursor() as cursor:
            if has_audio:
                audio_url = _save_song_audio(request, req.get('audio_url'), serial_no, audio_name)
                cursor.execute(
                    """
                    UPDATE song_book.song
                    SET album = %s, artist = %s, image = %s, thumbnail_url = %s, language = %s,
                        name = %s, serial_no = %s, song = %s, video_url = %s, audio_url = %s
                    WHERE id = %s
                    """,
                    [album, artist, image, thumbnail_url, language, name, serial_no, song, video_url, audio_url, song_id],
                )
            else:
                cursor.execute(
                    """
                    UPDATE song_book.song
                    SET album = %s, artist = %s, image = %s, thumbnail_url = %s, language = %s,
                        name = %s, serial_no = %s, song = %s, video_url = %s
                    WHERE id = %s
                    """,
                    [album, artist, image, thumbnail_url, language, name, serial_no, song, video_url, song_id],
                )

        _bump_cache_version('songs')
        return JsonResponse({
            "status": "success",
            "image": image,
            "thumbnail_url": thumbnail_url or _with_base_url(image),
        })

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve) or "BAD REQUEST"}, status=400)
    except Exception as e:
        return _server_error('update_song', e)
    
def delete_song(request):
    try:
        req = json.loads(request.body)
        token = req.get('token', '')
        with connection.cursor() as cursor:
            if not _is_valid_token(cursor, token):
                return JsonResponse({"status": "failed", "message": "Please Login"}, status=401)
        song_id = req.get('id')

        if song_id in (None, ''):
            return JsonResponse({"status": "failed", "message": "ID NOT FOUND"})

        old_files = []
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT image, audio_url FROM song_book.song WHERE id = %s",
                    [song_id],
                )
                row = cursor.fetchone()
                if row:
                    old_files = [row[0], row[1]]
                cursor.execute("DELETE FROM song_book.song WHERE id = %s", [song_id])

        for old_path in old_files:
            if old_path:
                delete_file(old_path)

        _bump_cache_version('songs')
        return JsonResponse({"status": "success"})

    except ValueError:
        # Invalid payload
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"})
    except Exception as e:
        return _server_error('delete_song', e)


def get_gallery_images(request):
    _drain_request_body(request)
    try:
        def build():
            with connection.cursor() as cursor:
                cursor.execute("""SELECT gl.name as gallery_name,gi.* FROM song_book.gallery_images gi
                            join gallery_list gl on gi.gallery_id=gl.id;""")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            for item in value:
                item['thumbnail_url'] = _with_base_url(item.get('thumbnail_url')) if item.get('thumbnail_url') else _get_thumbnail_url(item.get('image_url'))
            return {"data": value, "status": "success"}

        return _json_response_cached(request, 'gallery_images:all', build)
    except Exception as e:
        return _server_error('get_gallery_images', e)


def get_gallery_list(request):
    _drain_request_body(request)
    try:
        def build():
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM song_book.gallery_list")
                desc = cursor.description
                value = [dict(zip([col[0] for col in desc], row))
                         for row in cursor.fetchall()]
            return {"data": value, "status": "success"}

        return _json_response_cached(request, 'gallery_list:all', build)
    except Exception as e:
        return _server_error('get_gallery_list', e)
   
def add_gallery_list(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        name = body.get('name', '')
        status = body.get('status', 0)

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Check mandatory fields
            if not (name and status is not None):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # Check if gallery name already exists
            cursor.execute("SELECT COUNT(*) AS count FROM song_book.gallery_list WHERE name=%s;", (name,))
            count_value = cursor.fetchone()[0]
            if count_value > 0:
                return JsonResponse({"message": "Gallery Already Exists", "status": "failed"})

            # Insert new gallery
            cursor.execute(
                "INSERT INTO song_book.gallery_list (name, status) VALUES (%s, %s);",
                (name, status)
            )

        cache.delete_many(['gallery_list:all', 'gallery_list:all:gz'])
        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return _server_error('add_gallery_list', e)
 
def set_gallery_images(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        gallery_id = body.get('gallery_id', '')
        status = body.get('status', '')
        files = body.get('file', [])
        file_names = body.get('file_name', [])

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with transaction.atomic():
            with connection.cursor() as cursor:
                # Check auth token
                cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
                auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
                if not auth_values:
                    return JsonResponse({"message": "Please Login", "status": "failed"})

                # Check mandatory fields
                if not (gallery_id and status and files and file_names and len(files) == len(file_names)):
                    return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

                # Upload files and insert records
                uploaded_items = []
                for file_obj, file_name in zip(files, file_names):
                    image_url = upload_file(file_obj, file_name, f'gallery/{gallery_id}')
                    thumbnail_url = _get_db_thumbnail_url(image_url)
                    cursor.execute(
                        "INSERT INTO song_book.gallery_images (file_name, image_url, thumbnail_url, status, gallery_id) "
                        "VALUES (%s, %s, %s, %s, %s);",
                        (file_name, image_url, thumbnail_url, status, gallery_id)
                    )
                    uploaded_items.append({
                        "file_name": file_name,
                        "image_url": image_url,
                        "thumbnail_url": thumbnail_url or _get_thumbnail_url(image_url),
                    })
        cache.delete_many(['gallery_images:all', 'gallery_images:all:gz'])
        return JsonResponse({
            "message": "Uploaded Successfully",
            "status": "success",
            "data": uploaded_items,
        })

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve)}, status=400)
    except Exception as e:
        return _server_error('set_gallery_images', e)  
 
def get_employee_document(request):
    try:
        body = json.loads(request.body)
        employee_id = body.get('employee_id', '')
        token = body.get('token', '')

        if not token:
            return JsonResponse({"message": "Please Login", "status": "failed"})

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Fetch employee documents
            cursor.execute(
                "SELECT * FROM song_book.employee_documents WHERE employee_id=%s;",
                (employee_id,)
            )
            documents = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            for doc in documents:
                doc['thumbnail_url'] = _with_base_url(doc.get('thumbnail_url')) if doc.get('thumbnail_url') else _get_thumbnail_url(doc.get('url'))

        return JsonResponse({"data": documents, "status": "success"})

    except Exception as e:
        return _server_error('get_employee_document', e)
     
def set_employee_document(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        employee_id = body.get('employee_id', '')
        user_id = body.get('user_id', '')
        file_obj = body.get('file', '')
        file_name = body.get('file_name', '')
        title = body.get('title', '')
        status = body.get('status', '')

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Check mandatory fields
            if not (file_name and file_obj and status):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # Upload file
            image_url = upload_file(file_obj, file_name, f'document/{employee_id}')
            thumbnail_url = _get_db_thumbnail_url(image_url)

            # Insert document record
            cursor.execute(
                "INSERT INTO song_book.employee_documents (document_name, url, thumbnail_url, status, employee_id, uploaded_by) "
                "VALUES (%s, %s, %s, %s, %s, %s);",
                (title, image_url, thumbnail_url, status, employee_id, user_id)
            )

        return JsonResponse({
            "message": "Uploaded Successfully",
            "status": "success",
            "url": image_url,
            "thumbnail_url": _get_thumbnail_url(image_url),
        })

    except ValueError as ve:
        return JsonResponse({"status": "failed", "message": str(ve)}, status=400)
    except Exception as e:
        return _server_error('set_employee_document', e)
     
def delete_employee_document(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        document_id = body.get('id', '')
        file_path = body.get('file', '')

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with transaction.atomic():
            with connection.cursor() as cursor:
                # Check auth token
                cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
                auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
                if not auth_values:
                    return JsonResponse({"message": "Please Login", "status": "failed"})

                # Check mandatory fields
                if not (document_id and file_path):
                    return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

                # Delete record from DB
                cursor.execute("DELETE FROM song_book.employee_documents WHERE id=%s;", (document_id,))

        # Delete the file after DB commit succeeds
        delete_file(file_path)

        return JsonResponse({"message": "Deleted Successfully", "status": "success"})

    except Exception as e:
        return _server_error('delete_employee_document', e) 
          
def delete_gallery_images(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        ids = body.get('id', [])
        images = body.get('image', [])

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        if not ids or not images or len(ids) != len(images):
            return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

        with transaction.atomic():
            with connection.cursor() as cursor:
                # Check auth token
                cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s AND expires_at > NOW();", (token,))
                auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
                if not auth_values:
                    return JsonResponse({"message": "Please Login", "status": "failed"})

                # Delete DB records atomically
                for doc_id in ids:
                    cursor.execute("DELETE FROM song_book.gallery_images WHERE id=%s;", (doc_id,))

        # Delete files after DB commit succeeds
        for file_path in images:
            delete_file(file_path)

        cache.delete_many(['gallery_images:all', 'gallery_images:all:gz'])
        return JsonResponse({"message": "Deleted Successfully", "status": "success"})

    except Exception as e:
        return _server_error('delete_gallery_images', e)  
     
     
def upload_file(image_base64, image_name, path):
    if not image_base64:
        return ''
    try:
        # Clean up file name and validate extension
        raw_name = os.path.basename(str(image_name or '').strip())
        stem, ext = os.path.splitext(raw_name)
        ext = ext.lower()
        if not ext or ext not in ALLOWED_UPLOAD_EXTENSIONS:
            raise ValueError(f"Unsupported file type: {ext or 'none'}")

        safe_stem = re.sub(r'[^a-zA-Z0-9._-]', '_', stem).strip('._-') or 'file'
        safe_name = f"{safe_stem}{ext}"

        payload = str(image_base64).strip()
        if payload.startswith('data:') and ',' in payload:
            payload = payload.split(',', 1)[1]

        uploaded_bytes = base64.b64decode(payload)
        if len(uploaded_bytes) > MAX_UPLOAD_BYTES:
            raise ValueError("File exceeds maximum allowed size (10 MB)")

        media_root = os.path.realpath(settings.MEDIA_ROOT)
        save_path = os.path.realpath(os.path.join(media_root, str(path).lstrip('/\\')))
        if not save_path.startswith(media_root + os.sep):
            raise ValueError("Invalid upload path")
        os.makedirs(save_path, exist_ok=True)

        file_path = os.path.join(save_path, safe_name)
        if os.path.exists(file_path):
            safe_name = f"{safe_stem}_{secrets.token_hex(4)}{ext}"
            file_path = os.path.join(save_path, safe_name)

        with open(file_path, 'wb') as f:
            f.write(uploaded_bytes)

        if os.path.exists(file_path):
            _create_thumbnail(file_path)
        else:
            logger.error("Uploaded file missing after write: %s", file_path)

        rel_dir = os.path.relpath(save_path, media_root).replace(os.sep, '/')
        return f'/media/{rel_dir}/{safe_name}'

    except Exception as e:
        logger.warning("Error saving uploaded file %s: %s", image_name, e)
        raise
def encrypt_aes(data: str) -> str:
    # Convert the key to bytes (ensure the key is 16 bytes long for AES-128)
    key = settings.USER_CIP_KEY.encode('utf-8')

    # Convert the data to bytes
    data_bytes = data.encode('utf-8')

    # Create AES cipher object in ECB mode (no IV required)
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()

    # Ensure data is a multiple of block size (16 bytes for AES)
    pad_length = 16 - len(data_bytes) % 16
    padded_data = data_bytes + (chr(pad_length) * pad_length).encode('utf-8')

    # Encrypt the data
    encrypted_data = encryptor.update(padded_data) + encryptor.finalize()

    # Return encrypted data as a hex string (no IV used)
    return encrypted_data.hex()  # Return as hex string for easy storage

def decrypt_aes(encrypted_data: str) -> str:
    # Convert the key to bytes (ensure the key is 16 bytes long for AES-128)
    key = settings.USER_CIP_KEY.encode('utf-8')

    # Convert the hexadecimal string back to bytes
    encrypted_data_bytes = bytes.fromhex(encrypted_data)

    # Create AES cipher object in ECB mode (no IV required)
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    decryptor = cipher.decryptor()

    # Decrypt the data
    decrypted_data = decryptor.update(encrypted_data_bytes) + decryptor.finalize()

    # Remove padding
    pad_length = decrypted_data[-1]
    return decrypted_data[:-pad_length].decode('utf-8') 


def delete_file(image):
    """Safely delete a local /media/ file (or full local URL) and its sibling WebP thumbnail."""
    if not image:
        return False
    url_str = _strip_base_media_url(image)
    if not url_str:
        return False
    try:
        media_root = os.path.realpath(settings.MEDIA_ROOT)
        rel_path = url_str[len('/media/'):].lstrip('/\\')
        file_path = os.path.realpath(os.path.join(media_root, rel_path))
        if not file_path.startswith(media_root + os.sep):
            logger.warning("Blocked unsafe delete path: %s", image)
            return False

        deleted = False
        if os.path.isfile(file_path):
            os.remove(file_path)
            deleted = True

        thumb_url = _thumbnail_rel_url(url_str)
        if thumb_url:
            thumb_rel = thumb_url[len('/media/'):].lstrip('/\\')
            thumb_path = os.path.realpath(os.path.join(media_root, thumb_rel))
            if thumb_path.startswith(media_root + os.sep) and os.path.isfile(thumb_path):
                os.remove(thumb_path)
                deleted = True

        return deleted
    except Exception as e:
        logger.warning("Error deleting file %s: %s", image, e)
        return False