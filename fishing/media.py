from pathlib import PurePosixPath

from django.http import FileResponse, Http404
from django.views.decorators.http import require_safe

from .models import Fish


BROWSER_IMAGE_TYPES = {
    '.avif': 'image/avif',
    '.gif': 'image/gif',
    '.jpeg': 'image/jpeg',
    '.jpg': 'image/jpeg',
    '.png': 'image/png',
    '.webp': 'image/webp',
}


@require_safe
def product_photo(request, filename):
    """Serve a catalog photo without exposing other uploaded media."""
    content_type = BROWSER_IMAGE_TYPES.get(PurePosixPath(filename).suffix.lower())
    if not content_type or '\\' in filename:
        raise Http404

    image_name = f'fish_images/{filename}'
    if not Fish.objects.filter(image=image_name).exists():
        raise Http404

    storage = Fish._meta.get_field('image').storage
    try:
        photo = storage.open(image_name, 'rb')
    except FileNotFoundError as exc:
        raise Http404 from exc

    response = FileResponse(photo, content_type=content_type)
    response['X-Content-Type-Options'] = 'nosniff'
    response['Content-Security-Policy'] = "default-src 'none'; sandbox"
    return response
