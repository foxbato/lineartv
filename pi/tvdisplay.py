"""The channel number on a 7-segment display, like a cable box: a TM1637
(any 2 GPIO pins), an HT16K33 backpack (I2C) or a MAX7219 (SPI).

Used by tvremote.py. In tvchannel.conf:
    DISPLAY=tm1637          (or ht16k33, max7219; empty for none)
    DISPLAY_PINS=23,24      TM1637: CLK,DIO as GPIO numbers (default 23,24)
    DISPLAY_ADDR=0x70       HT16K33: I2C address (default 0x70, bus 1)
    DISPLAY_SPI=0           MAX7219: SPI chip select (default 0: CE0, pin 24)
    DISPLAY_BRIGHTNESS=4    1 (dim) to 8 (bright)
"""
import os
import time

# segments: bit 0 = a (top), 1 = b, 2 = c, 3 = d (bottom), 4 = e, 5 = f, 6 = g (middle), 7 = dp
FONT = {"0": 0x3F, "1": 0x06, "2": 0x5B, "3": 0x4F, "4": 0x66, "5": 0x6D, "6": 0x7D, "7": 0x07,
        "8": 0x7F, "9": 0x6F, "-": 0x40, " ": 0x00, "_": 0x08, "C": 0x39, "H": 0x76, "E": 0x79,
        "r": 0x50, "o": 0x5C, "n": 0x54, "A": 0x77, "b": 0x7C, "d": 0x5E, "F": 0x71, "P": 0x73,
        "I": 0x30, "t": 0x78, "S": 0x6D}   # I on the left segments, unlike 1; S as 5


def segments(text, width):
    """text right-aligned in `width` digits, as segment bytes (left to right).
    A '.' lights the decimal point of the digit before it."""
    out = []
    for ch in str(text):
        if ch == "." and out:
            out[-1] |= 0x80
        else:
            out.append(FONT.get(ch, FONT.get(ch.upper(), 0x00)))
    out = out[-width:]
    return [0x00] * (width - len(out)) + out


class Display:
    width = 4

    def show(self, text):
        self.write(segments(text, self.width))

    def write(self, segs):
        raise NotImplementedError

    def close(self):
        pass


# ---------------------------------------------------------------------------
# TM1637: a two-wire protocol of its own on any two GPIO pins (CLK, DIO).

def _gpiochip(lgpio):
    """The Pi's own GPIO chip (gpiochip0 on most models, 4 on early Pi 5 kernels)."""
    for n in range(6):
        try:
            h = lgpio.gpiochip_open(n)
        except Exception:
            continue
        try:
            label = lgpio.gpio_get_chip_info(h)[3]
        except Exception:
            label = ""
        if str(label).startswith("pinctrl-"):
            return h
        lgpio.gpiochip_close(h)
    raise OSError("no Raspberry Pi GPIO chip found")


class LgpioPins:
    """The two pins through lgpio (works on every Pi, the Pi 5 too)."""

    def __init__(self, clk, dio):
        os.environ.setdefault("LG_WD", "/tmp")     # lgpio needs a writable folder of its own
        import lgpio
        self.lg = lgpio
        self.h = _gpiochip(lgpio)
        self.clk, self.dio = clk, dio
        lgpio.gpio_claim_output(self.h, clk, 1)
        lgpio.gpio_claim_output(self.h, dio, 1)

    def set(self, pin, level):
        self.lg.gpio_write(self.h, self.clk if pin == "clk" else self.dio, level)

    def release_dio(self):              # let the chip pull DIO low for its acknowledge
        self.lg.gpio_claim_input(self.h, self.dio)

    def read_dio(self):
        return self.lg.gpio_read(self.h, self.dio)

    def drive_dio(self, level):
        self.lg.gpio_claim_output(self.h, self.dio, level)

    def close(self):
        try:
            self.lg.gpiochip_close(self.h)
        except Exception:
            pass


class TM1637(Display):
    BIT_SECS = 5e-6

    def __init__(self, clk=23, dio=24, brightness=4, pins=None):
        self.pins = pins or LgpioPins(clk, dio)
        self.level = max(0, min(7, brightness - 1))     # the chip has 8 levels: 0-7

    def _wait(self):
        time.sleep(self.BIT_SECS)

    def _start(self):
        self.pins.set("dio", 0)
        self._wait()

    def _stop(self):
        self.pins.set("clk", 0)
        self._wait()
        self.pins.set("dio", 0)
        self._wait()
        self.pins.set("clk", 1)
        self._wait()
        self.pins.set("dio", 1)
        self._wait()

    def _byte(self, b):
        for i in range(8):                      # least significant bit first
            self.pins.set("clk", 0)
            self._wait()
            self.pins.set("dio", (b >> i) & 1)
            self._wait()
            self.pins.set("clk", 1)
            self._wait()
        self.pins.set("clk", 0)                 # the ninth clock: the chip acknowledges
        self.pins.release_dio()
        self._wait()
        self.pins.set("clk", 1)
        self._wait()
        self.pins.read_dio()                    # (not checked: nothing to do differently)
        self.pins.set("clk", 0)
        self.pins.drive_dio(0)
        self._wait()

    def write(self, segs):
        self._start()
        self._byte(0x40)                        # write data, address auto-increments
        self._stop()
        self._start()
        self._byte(0xC0)                        # from the first digit
        for s in segs:
            self._byte(s)
        self._stop()
        self._start()
        self._byte(0x88 | self.level)           # display on, brightness
        self._stop()

    def close(self):
        self.pins.close()


# ---------------------------------------------------------------------------
# HT16K33 (the Adafruit-style 4-digit backpack) on I2C bus 1.

class I2CBus:
    I2C_SLAVE = 0x0703

    def __init__(self, addr, bus=1):
        import fcntl
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        fcntl.ioctl(self.fd, self.I2C_SLAVE, addr)

    def send(self, data):
        os.write(self.fd, bytes(data))

    def close(self):
        os.close(self.fd)


class HT16K33(Display):
    POSITIONS = (0, 1, 3, 4)            # RAM slots of the four digits (2 is the colon)

    def __init__(self, addr=0x70, brightness=4, bus=None):
        self.bus = bus or I2CBus(addr)
        self.bus.send([0x21])                                   # oscillator on
        self.bus.send([0xE0 | max(0, min(15, brightness * 2 - 1))])
        self.bus.send([0x81])                                   # display on, no blinking

    def write(self, segs):
        ram = [0x00] * 10                                       # 5 slots of 2 bytes, from address 0
        for pos, s in zip(self.POSITIONS, segs):
            ram[pos * 2] = s
        self.bus.send([0x00] + ram)

    def close(self):
        self.bus.close()


# ---------------------------------------------------------------------------
# MAX7219: 8 digits on SPI (CE0 or CE1).

class SPIBus:
    def __init__(self, cs=0):
        import spidev
        self.spi = spidev.SpiDev()
        self.spi.open(0, cs)
        self.spi.max_speed_hz = 1000000
        self.spi.mode = 0

    def send(self, data):
        self.spi.xfer2(list(data))

    def close(self):
        self.spi.close()


class MAX7219(Display):
    width = 8

    def __init__(self, cs=0, brightness=4, bus=None):
        self.bus = bus or SPIBus(cs)
        for reg, val in ((0x0F, 0x00),                  # display test off
                         (0x09, 0x00),                  # no BCD decoding: raw segments
                         (0x0B, 0x07),                  # all 8 digits
                         (0x0A, max(0, min(15, brightness * 2 - 1))),
                         (0x0C, 0x01)):                 # leave shutdown
            self.bus.send([reg, val])

    @staticmethod
    def _order(s):
        """Our bit order (a = bit 0) to the MAX7219's (dp a b c d e f g, high to low)."""
        out = 0x80 if s & 0x80 else 0
        for bit, maxbit in ((0, 6), (1, 5), (2, 4), (3, 3), (4, 2), (5, 1), (6, 0)):
            if s & (1 << bit):
                out |= 1 << maxbit
        return out

    def write(self, segs):
        for i, s in enumerate(segs):                    # register 8 is the leftmost digit
            self.bus.send([8 - i, self._order(s)])

    def close(self):
        self.bus.close()


def fromconf(conf):
    """The display tvchannel.conf asks for, or None."""
    kind = (conf.get("DISPLAY") or "").strip().lower()
    if not kind or kind in ("none", "off", "no"):
        return None
    try:
        bright = int(conf.get("DISPLAY_BRIGHTNESS") or 4)
    except ValueError:
        bright = 4
    bright = max(1, min(8, bright))
    if kind == "tm1637":
        pins = [int(p) for p in (conf.get("DISPLAY_PINS") or "23,24").replace(" ", ",").split(",") if p]
        if len(pins) != 2:
            raise ValueError("DISPLAY_PINS is CLK,DIO as two GPIO numbers, e.g. 23,24")
        return TM1637(pins[0], pins[1], bright)
    if kind == "ht16k33":
        return HT16K33(int(conf.get("DISPLAY_ADDR") or "0x70", 0), bright)
    if kind == "max7219":
        return MAX7219(int(conf.get("DISPLAY_SPI") or 0), bright)
    raise ValueError(f"DISPLAY={kind}: use tm1637, ht16k33 or max7219")
