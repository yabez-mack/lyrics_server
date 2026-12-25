import json
from pyexpat import model
import random
from django.shortcuts import render
from django.http import HttpResponse
from django.http import JsonResponse
from django.core import serializers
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
from django.db import connection, connections, router
import secrets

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

        # ✅ Encrypt password
        encrypted_password = encrypt_aes(password)

        # ✅ Use Django default DB
        cursor = connections['default'].cursor()

        # ✅ Parameterized query (SAFE)
        cursor.execute("""
            SELECT user_id, username, full_name, user_type
            FROM song_book.user_details
            WHERE username = %s AND password = %s
        """, [user_name, encrypted_password])

        row = cursor.fetchone()

        # ✅ Check user exists
        if not row:
            return JsonResponse({
                "message": "Invalid credentials",
                "status": "failed"
            })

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

    except Exception as e:
        return JsonResponse({
            "status": "failed",
            "message": str(e)
        })
            
def validate_token(request):
    try:
        body = json.loads(request.body)
        token = body.get('token')

        if not token:
            return JsonResponse({
                "message": "Token required",
                "status": "failed"
            })

        cursor = connections['default'].cursor()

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
                    ORDER BY ma.module_id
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
            "token":token
        }

        return JsonResponse({
            "data": user,
            "status": "success"
        })

    except Exception as e:
        return JsonResponse({
            "status": "failed",
            "message": str(e)
        })
   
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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
            cursor.execute(
                "INSERT INTO song_book.dashboard_casrol (title, image, status, detail, type) VALUES (%s, %s, %s, %s, %s);",
                (title, image_url, status, detail, type_)
            )

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
            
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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
            cursor.execute(
                "INSERT INTO song_book.events (event_name, image, status, detail, event_start_date, event_end_date) "
                "VALUES (%s, %s, %s, %s, %s, %s);",
                (title, image_url, status, detail, event_start_date, event_end_date)
            )

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
    

def get_events(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM song_book.events")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]

        if len(value) > 0:
            return JsonResponse({"data": value, "status": "success"})
        else:
            return JsonResponse({"message": "No Data Found", "status": "failed"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def get_image_casrol(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM song_book.dashboard_casrol")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]

        if len(value) > 0:
            return JsonResponse({"data": value, "status": "success"})
        else:
            return JsonResponse({"message": "No Data Found", "status": "failed"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
            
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
                # Query to validate token
                cursor.execute("""SELECT * FROM song_book.auth_tokens WHERE token = %s;""", [token])
                desc = cursor.description
                values = [dict(zip([col[0] for col in desc], row)) for row in cursor.fetchall()]

                if values:
                    # All required fields are present
                    if username and password and status and user_type and full_name:
                        encrypted_password = encrypt_aes(password)  # Encrypt password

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
                        """, (user_id, username, encrypted_password, full_name, created_by, status, user_type, image))

                        return JsonResponse({"message": "User Created Successfully", "status": "success"})
                    else:
                        return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})
                else:
                    return JsonResponse({"message": "Invalid Token", "status": "failed"})
        else:
            return JsonResponse({"message": "Token is required", "status": "failed"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})     
            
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

        with connection.cursor() as cursor:
            # ✅ Validate token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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
                status, family_image, comment, branch, gender, blood_group
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s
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
                body.get('blood_group')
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

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
            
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

        with connection.cursor() as cursor:
            # ✅ Validate token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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
                branch=%s, gender=%s, reg_id=%s, blood_group=%s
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

        return JsonResponse({"message": "Updated Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
            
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
    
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})  
    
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
    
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 

def get_latest_employee_id(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        cursor = connection.cursor()

        # ✅ Validate token (SAFE)
        cursor.execute(
            "SELECT 1 FROM song_book.auth_tokens WHERE token=%s;",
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
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
    
def get_latest_song_no(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        cursor = connection.cursor()

        # ✅ Validate token (SAFE)
        cursor.execute(
            "SELECT 1 FROM song_book.auth_tokens WHERE token=%s;",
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
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})  
    
def get_field_report(request):
    try:
        body = json.loads(request.body)

        token = body.get('token', '')
        employee_id = body.get('employee_id', '')
        year = body.get('year', '')
        month = body.get('month', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        cursor = connection.cursor()

        # ✅ Validate token
        cursor.execute(
            "SELECT 1 FROM song_book.auth_tokens WHERE token=%s;",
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
            LEFT JOIN song_book.branch br ON emp.branch = br.branch_name
            LEFT JOIN song_book.mission_field mis ON emp.field_name = mis.id
            WHERE {where_clause}
        """

        cursor.execute(query, params)

        columns = [col[0] for col in cursor.description]
        data = [dict(zip(columns, row)) for row in cursor.fetchall()]

        return JsonResponse({"data": data, "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
    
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

        cursor = connection.cursor()

        # ✅ Validate token (SAFE)
        cursor.execute(
            "SELECT 1 FROM song_book.auth_tokens WHERE token=%s;",
            (token,)
        )
        if not cursor.fetchone():
            return JsonResponse({"message": "Invalid User", "status": "failed"})

        # ✅ Start transaction (important)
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

        connection.commit()

        return JsonResponse({"message": "Module Access Saved", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
    
def get_users(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Mandatory Fields Required"})

        with connection.cursor() as cursor:
            # Validate token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]

            if not auth_values:
                return JsonResponse({"message": "Invalid User", "status": "failed"})

            # Fetch users (excluding admin id=1)
            cursor.execute(
                "SELECT user_id, username, full_name, user_type FROM song_book.user_details WHERE id != %s;",
                (1,)
            )
            users = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]

        return JsonResponse({"data": users, "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
    
def get_module_access(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')

        if not token:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        cursor = connection.cursor()

        # ✅ Validate token + get user_id & user_type
        cursor.execute("""
            SELECT ud.user_id, ud.user_type
            FROM song_book.auth_tokens atk
            JOIN song_book.user_details ud ON ud.user_id = atk.user_id
            WHERE atk.token = %s;
        """, (token,))
        
        user = cursor.fetchone()

        if not user:
            return JsonResponse({"status": "failed", "message": "Invalid User"})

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
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
    
def get_all_module_access(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        user_id = body.get('user_id', '')

        if not token or not user_id:
            return JsonResponse({"status": "failed", "message": "Please Login"})

        with connection.cursor() as cursor:
            # Check token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s", [token])
            token_result = cursor.fetchall()
            if not token_result:
                return JsonResponse({"status": "failed", "message": "Please Login"})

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
                            FROM module_access ma 
                            WHERE ma.user_id = ud.user_id 
                            AND ma.module_id = m.id
                        ) THEN 1
                        ELSE 2
                    END AS access_status
                FROM modules m
                CROSS JOIN user_details ud
                WHERE ud.user_id = %s;
            """, [user_id])

            columns = [col[0] for col in cursor.description]
            modules = [dict(zip(columns, row)) for row in cursor.fetchall()]

        return JsonResponse({"data": modules, "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
    
def get_employees(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT emp.*,branch.branch_name,desig.designation_name FROM song_book.employee emp
left join song_book.branch branch on emp.branch=branch.id
left join song_book.designation desig on emp.designation=desig.id""")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
            for val in value:
                cursor.execute("SELECT * FROM song_book.employee_children WHERE emp_id = %s", [val['id']])
                desc = cursor.description
                values = [dict(zip([col[0] for col in desc], row))
                          for row in cursor.fetchall()]
                val['children'] = values
        return JsonResponse({"data": value, "status": "success"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def get_branch(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM song_book.branch")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
        return JsonResponse({"data": value, "status": "success"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def get_designation(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM song_book.designation")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
        return JsonResponse({"data": value, "status": "success"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def get_year(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM song_book.year;")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
        return JsonResponse({"data": value, "status": "success"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def get_fields(request):
    try:
        body = json.loads(request.body) if request.body else {}
        branch_id = body.get('branch_id', '')
        with connection.cursor() as cursor:
            if branch_id not in (None, ''):
                cursor.execute("SELECT * FROM song_book.mission_field WHERE branch_id = %s", [branch_id])
            else:
                cursor.execute("SELECT * FROM song_book.mission_field")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
        return JsonResponse({"data": value, "status": "success"})
    except ValueError:
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


        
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


def get_songs(request):
    if request.method == 'OPTIONS':
        return HttpResponse(status=204)
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM song_book.song")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
        for item in value:
            audio_url = item.get('audio_url') or ''
            item['audio_url'] = _make_full_url(request, audio_url) if audio_url.startswith('/media/') else audio_url
        return JsonResponse({"data": value, "status": "success"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})

def add_song(request):
    try:
        req = json.loads(request.body)
        album = req.get('album') or ''
        artist = req.get('artist') or ''
        image = req.get('image') or ''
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

        audio_url = _save_song_audio(request, audio_data, serial_no, audio_name)

        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO song_book.song
                (album, artist, image, language, name, serial_no, song, video_url, audio_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [album, artist, image, language, name, serial_no, song, video_url, audio_url],
            )

        return JsonResponse({"status": "success"})

    except ValueError:
        # Invalid payload
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def update_song(request):
    try:
        req = json.loads(request.body)
        song_id = req.get('id')
        album = req.get('album') or ''
        artist = req.get('artist') or ''
        image = req.get('image') or ''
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

        with connection.cursor() as cursor:
            if has_audio:
                audio_url = _save_song_audio(request, req.get('audio_url'), serial_no, audio_name)
                cursor.execute(
                    """
                    UPDATE song_book.song
                    SET album = %s, artist = %s, image = %s, language = %s,
                        name = %s, serial_no = %s, song = %s, video_url = %s, audio_url = %s
                    WHERE id = %s
                    """,
                    [album, artist, image, language, name, serial_no, song, video_url, audio_url, song_id],
                )
            else:
                cursor.execute(
                    """
                    UPDATE song_book.song
                    SET album = %s, artist = %s, image = %s, language = %s,
                        name = %s, serial_no = %s, song = %s, video_url = %s
                    WHERE id = %s
                    """,
                    [album, artist, image, language, name, serial_no, song, video_url, song_id],
                )

        return JsonResponse({"status": "success"})

    except ValueError:
        # Invalid payload
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
    
def delete_song(request):
    try:
        req = json.loads(request.body)
        song_id = req.get('id')

        if song_id in (None, ''):
            return JsonResponse({"status": "failed", "message": "ID NOT FOUND"})

        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM song_book.song WHERE id = %s", [song_id])

        return JsonResponse({"status": "success"})

    except ValueError:
        # Invalid payload
        return JsonResponse({"status": "failed", "message": "BAD REQUEST"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def get_gallery_images(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT gl.name as gallery_name,gi.* FROM song_book.gallery_images gi
                        join gallery_list gl on gi.gallery_id=gl.id;""")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
        return JsonResponse({"data": value, "status": "success"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})


def get_gallery_list(request):
    _drain_request_body(request)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM song_book.gallery_list")
            desc = cursor.description
            value = [dict(zip([col[0] for col in desc], row))
                     for row in cursor.fetchall()]
        return JsonResponse({"data": value, "status": "success"})
    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
   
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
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

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})
 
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

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Check mandatory fields
            if not (gallery_id and status and files and file_names and len(files) == len(file_names)):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # Upload files and insert records
            for file_obj, file_name in zip(files, file_names):
                image_url = upload_file(file_obj, file_name, f'gallery/{gallery_id}')
                cursor.execute(
                    "INSERT INTO song_book.gallery_images (file_name, image_url, status, gallery_id) "
                    "VALUES (%s, %s, %s, %s);",
                    (file_name, image_url, status, gallery_id)
                )
        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})  
 
def get_employee_document(request):
    try:
        body = json.loads(request.body)
        employee_id = body.get('employee_id', '')
        token = body.get('token', '')

        if not token:
            return JsonResponse({"message": "Please Login", "status": "failed"})

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Fetch employee documents
            cursor.execute(
                "SELECT * FROM song_book.employee_documents WHERE employee_id=%s;",
                (employee_id,)
            )
            documents = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]

        return JsonResponse({"data": documents, "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
     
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
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Check mandatory fields
            if not (file_name and file_obj and status):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # Upload file
            image_url = upload_file(file_obj, file_name, f'document/{employee_id}')

            # Insert document record
            cursor.execute(
                "INSERT INTO song_book.employee_documents (document_name, url, status, employee_id, uploaded_by) "
                "VALUES (%s, %s, %s, %s, %s);",
                (title, image_url, status, employee_id, user_id)
            )

        return JsonResponse({"message": "Uploaded Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
     
def delete_employee_document(request):
    try:
        body = json.loads(request.body)
        token = body.get('token', '')
        document_id = body.get('id', '')
        file_path = body.get('file', '')

        if not token:
            return JsonResponse({"message": "Please Enter Username And Password", "status": "failed"})

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Check mandatory fields
            if not (document_id and file_path):
                return JsonResponse({"message": "Mandatory Fields Required", "status": "failed"})

            # Delete the file
            delete_file(file_path)

            # Delete record from DB
            cursor.execute("DELETE FROM song_book.employee_documents WHERE id=%s;", (document_id,))

        return JsonResponse({"message": "Deleted Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"}) 
          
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

        with connection.cursor() as cursor:
            # Check auth token
            cursor.execute("SELECT * FROM song_book.auth_tokens WHERE token=%s;", (token,))
            auth_values = [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]
            if not auth_values:
                return JsonResponse({"message": "Please Login", "status": "failed"})

            # Delete files and DB records
            for doc_id, file_path in zip(ids, images):
                delete_file(file_path)
                cursor.execute("DELETE FROM song_book.gallery_images WHERE id=%s;", (doc_id,))
        return JsonResponse({"message": "Deleted Successfully", "status": "success"})

    except Exception as e:
        return JsonResponse({"status": "failed", "message": f"Error: {str(e)}"})  
     
     
def upload_file(image_base64, image_name, path):
    if image_base64:
        try:
            # Clean up file name: remove slashes or backslashes
            image_name = os.path.basename(image_name)

            uploaded_image = base64.b64decode(image_base64)

            media_root = settings.MEDIA_ROOT
            print("MEDIA_ROOT:", media_root)

            save_path = os.path.join(media_root, path)
            os.makedirs(save_path, exist_ok=True)

            file_path = os.path.join(save_path, image_name)
            print("Saving file to:", file_path)

            with open(file_path, 'wb') as f:
                f.write(uploaded_image)

            if os.path.exists(file_path):
                print("File saved successfully.")
            else:
                print("File not found after writing.")

            file_url = f'/media/{path}/{image_name}'
            return file_url

        except Exception as e:
            print(f"Error saving image: {e}")
            raise
    else:
        print("No image provided")
        return ''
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
    if image:
        aws_access_key_id = settings.AWS_ACCESS_KEY_ID
        aws_secret_access_key = settings.AWS_SECRET_ACCESS_KEY
        aws_default_region = settings.AWS_DEFAULT_REGION
        
        
        session = boto3.Session()
        s3 = session.client(
            's3',
            aws_access_key_id=aws_access_key_id,
            aws_secret_access_key=aws_secret_access_key,
            region_name=aws_default_region
        )

        try:
           

            bucket_name = 'bcmmission'
           
            s3.delete_object(Bucket=bucket_name, Key=image)
            return True


        except Exception as e:
            print(f"An error occurred: {e}")
            return ''
    else:
        print('No image provided')
        return ''