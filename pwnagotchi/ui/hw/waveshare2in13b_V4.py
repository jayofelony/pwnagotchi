import logging
import time

import pwnagotchi.ui.fonts as fonts
from pwnagotchi.ui.hw.base import DisplayImpl
from PIL import Image

# Waveshare advises at least 180 s between refreshes of three-colour panels
MIN_REFRESH_SECONDS = 180


class Waveshare213bV4(DisplayImpl):
    def __init__(self, config):
        super(Waveshare213bV4, self).__init__(config, 'waveshare2in13b_v4')
        self._last_refresh = None

    def layout(self):
        fonts.setup(10, 9, 10, 35, 25, 9)
        self._layout['width'] = 250
        self._layout['height'] = 122
        self._layout['face'] = (0, 40)
        self._layout['name'] = (5, 20)
        self._layout['channel'] = (0, 0)
        self._layout['aps'] = (28, 0)
        self._layout['uptime'] = (185, 0)
        self._layout['line1'] = [0, 14, 250, 14]
        self._layout['line2'] = [0, 108, 250, 108]
        self._layout['friend_face'] = (0, 92)
        self._layout['friend_name'] = (40, 94)
        self._layout['shakes'] = (0, 109)
        self._layout['mode'] = (225, 109)
        self._layout['status'] = {
            'pos': (125, 20),
            'font': fonts.status_font(fonts.Medium),
            'max': 20
        }
        return self._layout

    def initialize(self):
        logging.info("initializing waveshare 2.13inb v2in13_V4 display")
        from pwnagotchi.ui.hw.libs.waveshare.epaper.v2in13b_v4.epd2in13b_V4 import EPD
        self._display = EPD()
        self.clear()

    def render(self, canvas):
        now = time.monotonic()
        if self._last_refresh is not None and now - self._last_refresh < MIN_REFRESH_SECONDS:
            return
        # in the red layer 1 means "no red"; all zeros would paint the whole panel red
        no_red = Image.new('1', canvas.size, 255)
        self._display.init()
        self._display.display(self._display.getbuffer(canvas), self._display.getbuffer(no_red))
        self._display.sleep()
        self._last_refresh = now

    def clear(self):
        self._display.init()
        self._display.Clear()
        self._display.sleep()
