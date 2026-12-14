'''Render seatmaps as images for Discord messages.'''

from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

from theater_alert.models import Event, Seatmap

LOGGER = logging.getLogger(__name__)

STAMPS = {
    'sold_out': ('[Ausgebucht!]', '#E74C3C'),
    'past': ('[Vergangen!]', '#808080'),
}
STAMP_TILT = -12
BLANK_SIZE = (640, 360)


def render_seatmap_image(
    event: Event,
    seatmap: Seatmap,
    checked_at: datetime,
    status_at: datetime | None = None,
    use_event_background: bool = True,
) -> bytes:
    '''Return the seatmap image with a status stamp for sold out or past events.
    
    Args:
        event: The event to render
        seatmap: The seatmap data and optional screenshot
        checked_at: When the check was performed
        status_at: When to determine the status (defaults to checked_at)
        use_event_background: If True and no screenshot exists, fetch from event URL
    '''
    image = _load_image(seatmap, event if use_event_background else None)
    status = event.notification_status(seatmap, status_at or checked_at)
    if status in STAMPS:
        text, color = STAMPS[status]
        image = _stamp(_grayscale(image), text, color)
    return _encode(image)


async def _fetch_eventim_seatmap(event: Event) -> bytes | None:
    """Fetch the seatmap image from the eventim website."""
    from playwright.async_api import async_playwright

    from theater_alert.theater.client import USER_AGENT, VIEWPORT
    
    page = None
    try:
        playwright = await async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context(
            locale='de-DE',
            timezone_id='Europe/Berlin',
            viewport=VIEWPORT,
            screen=VIEWPORT,
            device_scale_factor=1,
            is_mobile=False,
            has_touch=False,
            user_agent=USER_AGENT,
        )
        page = await context.new_page()
        
        # Navigate to the event's seatmap page
        await page.goto(event.url or event.ticket_url)
        await page.wait_for_selector('.leaflet-container', timeout=30_000)
        
        # Hide controls
        try:
            await page.add_style_tag(
                content='.leaflet-control-container { display: none !important; }'
            )
        except Exception:
            pass
        
        # Wait for tiles to load
        await page.wait_for_timeout(2000)
        
        # Try different selectors to capture the seatmap
        for selector in ('.leaflet-container', '#seatmap', '.leaflet-map-pane'):
            try:
                image_bytes = await page.locator(selector).screenshot(
                    type='png',
                    timeout=15_000,
                    animations='disabled',
                )
                await browser.close()
                await playwright.stop()
                return image_bytes
            except Exception:
                continue
        
        await browser.close()
        await playwright.stop()
    except Exception:
        # Silently fail - we'll use the fallback blank background
        if page:
            try:
                await page.close()
            except Exception:
                pass
    
    return None


def _load_image(seatmap: Seatmap, event: Event | None = None) -> Image.Image:
    if seatmap.screenshot:
        try:
            image = Image.open(io.BytesIO(seatmap.screenshot))
            image.load()
            return image.convert('RGB')
        except (UnidentifiedImageError, OSError, ValueError):
            pass
    
    # If no screenshot and event is provided, try to fetch from eventim.
    # The fetch is async and must not run on an active event loop (the
    # server renders from inside the loop, where asyncio.run() would fail
    # and only the blank fallback below applies). In a plain synchronous
    # context (tests, scripts) the fetch still runs.
    if event is not None and _no_running_loop():
        try:
            seatmap_bytes = asyncio.run(_fetch_eventim_seatmap(event))
            if seatmap_bytes:
                image = Image.open(io.BytesIO(seatmap_bytes))
                image.load()
                return image.convert('RGB')
        except Exception:
            LOGGER.exception('Could not fetch the eventim seatmap for event %s', event.id)

    # For sold out events without a screenshot, use a blank dark background
    return Image.new('RGB', BLANK_SIZE, '#151a20')


def _no_running_loop() -> bool:
    '''Whether no asyncio event loop is running in the current thread.'''
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return True
    return False


def _grayscale(image: Image.Image) -> Image.Image:
    return ImageOps.grayscale(image).convert('RGB')


def _font(size: int) -> ImageFont.ImageFont:
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:
        font = ImageFont.load_default()
    # Type checker doesn't know load_default returns ImageFont
    return font  # type: ignore[return-value]


def _stamp(image: Image.Image, text: str, color: str) -> Image.Image:
    font_size = max(16, min(image.height // 7, image.width // 7))
    font = _font(font_size)
    box = font.getbbox(text)
    text_width = box[2] - box[0]
    if text_width > image.width * 0.85:
        font_size = max(8, int(font_size * image.width * 0.85 / text_width))
        font = _font(font_size)
        box = font.getbbox(text)

    padding = max(8, font_size // 3)
    layer = Image.new(
        'RGBA',
        (box[2] - box[0] + padding * 2, box[3] - box[1] + padding * 2),
        (0, 0, 0, 0),
    )
    draw = ImageDraw.Draw(layer)
    stroke = max(1, font_size // 16)
    draw.text(
        (padding - box[0], padding - box[1]),
        text,
        font=font,
        fill=color,
        stroke_width=stroke,
        stroke_fill='#ffffff',
    )
    draw.rectangle(
        (
            padding // 2,
            padding // 2,
            layer.width - padding // 2,
            layer.height - padding // 2,
        ),
        outline=color,
        width=stroke,
    )

    layer = layer.rotate(STAMP_TILT, expand=True, resample=Image.Resampling.BICUBIC)
    result = image.convert('RGBA')
    result.alpha_composite(
        layer,
        ((image.width - layer.width) // 2, (image.height - layer.height) // 2),
    )
    return result.convert('RGB')


def _encode(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format='PNG', optimize=True)
    return output.getvalue()
