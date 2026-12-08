"""Crop and enlarge a single visible QR code from the login page."""

from io import BytesIO

import zxingcpp
from PIL import Image, ImageOps


def enlarge_login_qr(screenshot: bytes) -> bytes | None:
    with Image.open(BytesIO(screenshot)) as source:
        image = source.convert("RGB")
    codes = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode)
    if len(codes) != 1:
        return None
    position = codes[0].position
    corners = (position.top_left, position.top_right, position.bottom_left, position.bottom_right)
    left, right = min(p.x for p in corners), max(p.x for p in corners)
    top, bottom = min(p.y for p in corners), max(p.y for p in corners)
    if not (0 <= left < right < image.width and 0 <= top < bottom < image.height):
        return None
    cropped = image.crop((left, top, right + 1, bottom + 1))
    scale = max(1, (768 + max(cropped.size) - 1) // max(cropped.size))
    enlarged = cropped.resize((cropped.width * scale, cropped.height * scale), Image.Resampling.NEAREST)
    framed = ImageOps.expand(enlarged, border=max(enlarged.size) // 5, fill="white")
    output = BytesIO()
    framed.save(output, format="PNG")
    return output.getvalue()
