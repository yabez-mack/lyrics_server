from django.middleware.gzip import GZipMiddleware

COMPRESSIBLE_PREFIXES = ('text/', 'application/json', 'application/javascript', 'application/xml')


class SmartGZipMiddleware(GZipMiddleware):
    """GZip only compressible text/JSON responses; skip binary media and audio."""

    def process_response(self, request, response):
        if request.path.startswith('/media/'):
            return response
        content_type = response.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if not content_type.startswith(COMPRESSIBLE_PREFIXES):
            return response
        return super().process_response(request, response)


PRIVATE_MEDIA_PREFIXES = ('/media/staff/', '/media/document/')


class MediaCacheControlMiddleware:
    """Add Cache-Control headers to /media/ assets; prevent public caching of private staff/docs."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith('/media/') and response.status_code in (200, 304):
            if request.path.startswith(PRIVATE_MEDIA_PREFIXES):
                response['Cache-Control'] = 'private, no-store'
            else:
                response.setdefault('Cache-Control', 'public, max-age=86400')
        return response
