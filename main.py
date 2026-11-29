import csv
import json
import os
import re
import ssl
import statistics
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections import namedtuple
from datetime import datetime

from kivy.app import App
from kivy.clock import Clock
from kivy.core.clipboard import Clipboard
from kivy.core.window import Window
from kivy.graphics import Color, Line, RoundedRectangle
from kivy.metrics import dp, sp
from kivy.properties import StringProperty
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.floatlayout import FloatLayout
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.recycleboxlayout import RecycleBoxLayout
from kivy.uix.recycleview import RecycleView
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput
from kivy.utils import platform

MIN_INTENSITY = 1
MAX_INTENSITY = 5
CSV_HEADER = ["timestamp", "duration_seconds", "intensity", "interval_seconds"]
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
# (row property, column title, width hint) shared by the log header and rows
COLUMNS = [("ts", "Time", 0.42), ("dur", "Dur", 0.20), ("inten", "Int", 0.12), ("freq", "Freq", 0.26)]
GREEN = (0.2, 0.7, 0.3, 1)
YELLOW = (0.95, 0.8, 0.15, 1)
RED = (0.85, 0.2, 0.2, 1)
LEVEL_COLORS = {"green": GREEN, "yellow": YELLOW, "red": RED, "none": (0.45, 0.45, 0.5, 1)}
HEADER_BTN_WIDTH = dp(76)  # fixed so the log-header buttons never shrink below their text

# Labor-stage thresholds (start-to-start frequency, contraction duration), in seconds
FREQ_ACTIVE_S = 5 * 60
FREQ_TRANSITION_S = 3 * 60
DUR_ACTIVE_S = 45
DUR_TRANSITION_S = 60
SUSTAIN_S = 60 * 60  # the pace must hold for a full hour before heading to the hospital
RECENT_INTERVALS = 5  # the median of this many latest gaps defines the "current" pace
MILD_INTENSITY = 2  # frequent contractions at this intensity or below are likely false labor

GEMINI_MODEL = "gemini-3.5-flash"
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
GEMINI_TIMEOUT_S = 60
GEMINI_RETRIES = 4
KEY_ENV_VAR = "GEMINI_API_KEY"
KEY_FILE_NAME = "gemini_key.txt"
CONSENT_FILE_NAME = "ai_consent"
KEY_PAGE_URL = "aistudio.google.com/apikey"
GEMINI_SYSTEM_PROMPT = (
    "You are a supportive assistant reviewing a pregnant woman's contraction log. "
    "Analyze the pattern (frequency measured start-to-start, duration, intensity on a 1-5 scale, "
    "and how they are trending) and give brief, practical, plain-language advice. "
    "You are not a doctor: state that this is informational only, and tell her to contact her "
    "midwife or hospital if unsure, or right away if her water breaks, there is bleeding, "
    "the baby moves less, or the pain is severe."
)

Assessment = namedtuple("Assessment", "key level title message")
NO_DATA = Assessment(
    "none", "none", "No recommendation yet",
    "Log at least 3 contractions to get a recommendation.",
)


def start_intervals(entries):
    """Seconds from the previous contraction's start to each one's start (None for the first)."""
    starts = [datetime.strptime(ts, TIMESTAMP_FORMAT) for ts, _dur, _inten in entries]
    return [None] + [(b - a).total_seconds() for a, b in zip(starts, starts[1:])]


def _mean(values):
    return sum(values) / len(values)


def _median(values):
    return statistics.median(values)  # a single odd value cannot move it


def _is_mild(intensities, average=_mean):
    recorded = [i for i in intensities if i > 0]  # 0 only appears in logs saved on the old 0-5 scale
    return bool(recorded) and average(recorded) <= MILD_INTENSITY


def _held_for_an_hour(entries):
    """True if the active-labor pattern (5-1-1) covers the last full hour of contractions."""
    starts = [datetime.strptime(ts, TIMESTAMP_FORMAT) for ts, _dur, _inten in entries]
    window = [
        e for s, e in zip(starts, entries) if (starts[-1] - s).total_seconds() <= SUSTAIN_S
    ]
    span = (starts[-1] - datetime.strptime(window[0][0], TIMESTAMP_FORMAT)).total_seconds()
    if len(window) < 2 or span < SUSTAIN_S - FREQ_ACTIVE_S:  # allow one interval of slack
        return False
    return (
        span / (len(window) - 1) <= FREQ_ACTIVE_S
        and _mean([d for _ts, d, _i in window]) >= DUR_ACTIVE_S
        and not _is_mild([i for _ts, _d, i in window])
    )


def assess(entries):
    """Map the recent contraction pattern to a green / yellow / red recommendation."""
    intervals = [i for i in start_intervals(entries)[-RECENT_INTERVALS:] if i is not None]
    if len(intervals) < 2:
        return None
    recent = entries[-len(intervals):]
    freq = _median(intervals)
    dur = _median([d for _ts, d, _i in recent])
    mild = _is_mild([i for _ts, _d, i in recent], average=_median)
    pace = f"every ~{round(freq / 60, 1):g} min, lasting ~{dur:.0f}\u00a0s"

    if freq <= FREQ_TRANSITION_S and dur >= DUR_TRANSITION_S:
        return Assessment(
            "red", "red", "Transition - go now",
            f"Contractions {pace}.\nImmediate delivery-room care needed. Go to the hospital now.",
        )
    if freq <= FREQ_ACTIVE_S and dur >= DUR_ACTIVE_S:
        if mild:
            return Assessment(
                "green_mild", "green", "Frequent but mild",
                f"Contractions {pace}, but intensity is low.\nUsually false labor or dehydration: "
                "drink two large glasses of water and lie on your left side for 30 minutes "
                "to see if they fade. (If intensity isn't being set with +/-, ignore this.)",
            )
        if _held_for_an_hour(entries):
            return Assessment(
                "yellow_go", "yellow", "Active labor - head to the hospital",
                f"Contractions {pace}, and the pace has held for a full hour.\n"
                "Grab the hospital bag and go.",
            )
        return Assessment(
            "yellow", "yellow", "Active labor building",
            f"Contractions {pace}.\nKeep timing. If this holds for a full hour, head to the "
            "hospital. (Second or later vaginal birth: plan to leave at about every 3-4 min.)",
        )
    return Assessment(
        "green", "green", "Early labor",
        f"Contractions {pace}.\nStay home, rest, and eat a light snack. Keep timing.",
    )


def format_duration(seconds):
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    if hours:
        return f"{hours}:{rest // 60:02d}:{rest % 60:02d}"
    return f"{rest // 60:02d}:{rest % 60:02d}"


class LeftLabel(Label):
    """Label whose text is left-aligned and vertically centered."""

    def __init__(self, **kwargs):
        kwargs.setdefault("halign", "left")
        kwargs.setdefault("valign", "middle")
        super().__init__(**kwargs)
        self.bind(size=self._update_text_size)

    def _update_text_size(self, *_):
        self.text_size = self.size


class WrapButton(Button):
    """Button whose text is centered and wraps onto a second line instead of overflowing."""

    def __init__(self, **kwargs):
        kwargs.setdefault("halign", "center")
        kwargs.setdefault("valign", "middle")
        super().__init__(**kwargs)
        self.bind(size=self._update_text_size)

    def _update_text_size(self, *_):
        self.text_size = (self.width - dp(8), self.height)


class LogRow(BoxLayout):
    """One log line; the properties named in COLUMNS fill its column labels."""

    ts = StringProperty()
    dur = StringProperty()
    inten = StringProperty()
    freq = StringProperty()

    def __init__(self, **kwargs):
        super().__init__(padding=(dp(6), 0), **kwargs)
        for name, _title, hint in COLUMNS:
            label = LeftLabel(size_hint_x=hint, font_size=sp(20))
            self.bind(**{name: lambda _inst, value, label=label: setattr(label, "text", value)})
            self.add_widget(label)


class ContractionLog:
    """Persists contractions to a CSV file (timestamp, duration, intensity, interval)."""

    def __init__(self, path):
        self.path = path
        self.entries = []
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        with open(self.path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                self.entries.append(
                    (row["timestamp"], float(row["duration_seconds"]), int(row["intensity"]))
                )

    def intervals(self):
        return start_intervals(self.entries)

    def _save(self):
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(CSV_HEADER)
            for (timestamp, duration, intensity), interval in zip(self.entries, self.intervals()):
                writer.writerow(
                    [timestamp, f"{duration:.1f}", intensity,
                     "" if interval is None else f"{interval:.0f}"]
                )

    def add(self, start_dt, duration, intensity):
        self.entries.append((start_dt.strftime(TIMESTAMP_FORMAT), duration, intensity))
        self._save()

    def remove_last(self):
        if self.entries:
            self.entries.pop()
            self._save()

    def clear(self):
        self.entries.clear()
        self._save()


def load_api_key(folders):
    """The Gemini key from the environment, else from the first gemini_key.txt found in folders."""
    key = os.environ.get(KEY_ENV_VAR, "").strip()
    for folder in folders:
        if key:
            break
        path = os.path.join(folder, KEY_FILE_NAME)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
    return key


def save_api_key(folder, key):
    with open(os.path.join(folder, KEY_FILE_NAME), "w", encoding="utf-8") as f:
        f.write(key.strip())


def looks_like_api_key(text):
    """A single unspaced token of plausible length, as Google API keys are."""
    return re.fullmatch(r"[A-Za-z0-9_.\-]{30,100}", text) is not None


def open_url(url):
    """Open a web page in the phone's (or computer's) browser."""
    url = url if url.startswith("http") else f"https://{url}"
    if platform == "android":
        try:
            from jnius import autoclass

            intent = autoclass("android.content.Intent")
            uri = autoclass("android.net.Uri")
            activity = autoclass("org.kivy.android.PythonActivity").mActivity
            activity.startActivity(intent(intent.ACTION_VIEW, uri.parse(url)))
            return
        except Exception:
            pass
    webbrowser.open(url)


def build_prompt(log, assessment):
    """The CSV log plus the app's own rule-based assessment, as the question for Gemini."""
    lines = [",".join(CSV_HEADER)]
    for (timestamp, duration, intensity), interval in zip(log.entries, log.intervals()):
        lines.append(
            f"{timestamp},{duration:.1f},{intensity},{'' if interval is None else f'{interval:.0f}'}"
        )
    return (
        "Here is my contraction log (CSV; interval_seconds is start-to-start):\n"
        + "\n".join(lines)
        + f"\n\nThe app's rule-based assessment is: {assessment.title}. {assessment.message}\n\n"
        "Please analyze the pattern and advise me what to do now."
    )


def ask_gemini(prompt, api_key):
    """Send the prompt to Gemini and return the reply text. Blocking; run it off the UI thread."""
    body = json.dumps({
        "system_instruction": {"parts": [{"text": GEMINI_SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": prompt}]}],
    }).encode("utf-8")
    request = urllib.request.Request(
        GEMINI_URL, data=body,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
    )
    try:
        import certifi  # Android's Python has no system CA bundle

        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        context = ssl.create_default_context()
    for attempt in range(GEMINI_RETRIES):
        try:
            with urllib.request.urlopen(request, timeout=GEMINI_TIMEOUT_S, context=context) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and attempt < GEMINI_RETRIES - 1:
                time.sleep(2 * (attempt + 1))  # Gemini is intermittently overloaded
                continue
            try:
                detail = json.load(e)["error"]["message"]
            except Exception:
                detail = e.reason
            raise RuntimeError(f"Gemini error {e.code}: {detail}") from e
        except (urllib.error.URLError, OSError) as e:
            raise RuntimeError(f"Could not reach Gemini (check your internet connection): {e}") from e
    try:
        parts = data["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts).strip()
        # Kivy labels don't render Markdown, so drop the heading/bold/rule symbols
        text = re.sub(r"^\s*#+\s*", "", text, flags=re.M)
        text = re.sub(r"^\s*-{3,}\s*$", "", text, flags=re.M)
        return text.replace("**", "").replace("* ", "\u2022 ")
    except (KeyError, IndexError):
        raise RuntimeError("Gemini returned no answer (the response may have been blocked).")


def system_bar_insets():
    """(top, bottom) height in pixels of the status and navigation bars, or None if not yet known.

    Apps targeting Android 15+ are drawn edge-to-edge, so content must avoid the bars itself.
    """
    if platform != "android":
        return 0, 0
    try:
        from jnius import autoclass

        activity = autoclass("org.kivy.android.PythonActivity").mActivity
        insets = activity.getWindow().getDecorView().getRootWindowInsets()
        if insets is None:
            return None
        bars = insets.getInsets(autoclass("android.view.WindowInsets$Type").systemBars())
        return bars.top, bars.bottom
    except Exception:
        return 0, 0


class ContractionApp(App):
    title = "Contraction Timer"
    BASE_PADDING = dp(12)

    def apply_system_bar_insets(self, *_):
        insets = system_bar_insets()
        if insets is None:
            return  # decor view not attached yet; the interval retries
        top, bottom = insets
        pad = self.BASE_PADDING
        self.root.padding = [pad, pad + top, pad, pad + bottom]
        self.inset_event.cancel()

    def build(self):
        Window.clearcolor = (0.08, 0.08, 0.1, 1)
        Window.softinput_mode = "below_target"  # keep the key field visible above the keyboard
        self.log = ContractionLog(os.path.join(self.user_data_dir, "contractions.csv"))
        self.start_time = None  # monotonic start
        self.start_dt = None  # wall-clock start
        self.intensity = MIN_INTENSITY
        self.alert_key = None
        self.on_resume_hook = None  # set while the API-key dialog waits for the user's return

        root = BoxLayout(orientation="vertical", padding=self.BASE_PADDING, spacing=dp(10))

        # Upper half: timer, start/stop and intensity controls
        controls = BoxLayout(orientation="vertical", size_hint_y=0.5, spacing=dp(10))

        timer_row = FloatLayout(size_hint_y=0.3)
        self.timer_label = Label(text="00:00", font_size=sp(80), pos_hint={"x": 0, "y": 0})
        self.status_btn = Button(
            size_hint=(None, None), size=(dp(48), dp(48)),
            pos_hint={"right": 1, "top": 1}, background_normal="", background_down="",
        )
        self.status_btn.bind(on_release=lambda *_: self.show_alert(self.current_result))
        timer_row.add_widget(self.timer_label)
        timer_row.add_widget(self.status_btn)
        controls.add_widget(timer_row)

        self.toggle_btn = Button(
            text="START", font_size=sp(52), bold=True, background_normal="",
            background_color=GREEN, size_hint_y=0.45,
        )
        self.toggle_btn.bind(on_release=self.toggle)
        controls.add_widget(self.toggle_btn)

        row = BoxLayout(size_hint_y=0.25, spacing=dp(10))
        minus = Button(text="-", font_size=sp(60), size_hint_x=0.25)
        minus.bind(on_release=lambda *_: self.change_intensity(-1))
        self.intensity_label = Label(text=f"Intensity: {MIN_INTENSITY}", font_size=sp(30))
        plus = Button(text="+", font_size=sp(60), size_hint_x=0.25)
        plus.bind(on_release=lambda *_: self.change_intensity(1))
        row.add_widget(minus)
        row.add_widget(self.intensity_label)
        row.add_widget(plus)
        controls.add_widget(row)
        root.add_widget(controls)

        # Lower half: log window
        log_panel = BoxLayout(orientation="vertical", size_hint_y=0.5, padding=dp(6), spacing=dp(4))
        with log_panel.canvas.before:
            Color(0.15, 0.15, 0.19, 1)
            panel_bg = RoundedRectangle(radius=[dp(10)])
            Color(0.4, 0.4, 0.5, 1)
            panel_border = Line(width=1.2)

        def update_panel_graphics(*_):
            panel_bg.pos, panel_bg.size = log_panel.pos, log_panel.size
            x, y = log_panel.pos
            w, h = log_panel.size
            panel_border.rounded_rectangle = (x, y, w, h, dp(10))

        log_panel.bind(pos=update_panel_graphics, size=update_panel_graphics)

        header = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(4))
        undo = WrapButton(text="Undo last", size_hint_x=None, width=HEADER_BTN_WIDTH, font_size=sp(15))
        undo.bind(on_release=self.undo_last)
        clear = WrapButton(text="Clear log", size_hint_x=None, width=HEADER_BTN_WIDTH, font_size=sp(15))
        clear.bind(on_release=self.confirm_clear)
        ask_ai = WrapButton(text="Ask AI", size_hint_x=None, width=HEADER_BTN_WIDTH, font_size=sp(15))
        ask_ai.bind(on_release=self.ask_ai)
        header.add_widget(LeftLabel(text="Log", font_size=sp(20), padding=(dp(6), 0)))
        header.add_widget(undo)
        header.add_widget(clear)
        header.add_widget(ask_ai)
        log_panel.add_widget(header)

        columns = BoxLayout(size_hint_y=None, height=dp(28), padding=(dp(6), 0))
        for _name, title, hint in COLUMNS:
            columns.add_widget(
                LeftLabel(text=title, size_hint_x=hint, font_size=sp(16), color=(0.7, 0.7, 0.8, 1))
            )
        log_panel.add_widget(columns)

        self.rv = RecycleView()
        rv_layout = RecycleBoxLayout(
            orientation="vertical", size_hint_y=None, default_size=(None, dp(40)),
            default_size_hint=(1, None),
        )
        rv_layout.bind(minimum_height=rv_layout.setter("height"))
        self.rv.add_widget(rv_layout)
        # must be set after the layout manager is attached, otherwise it is ignored
        self.rv.viewclass = LogRow
        log_panel.add_widget(self.rv)
        root.add_widget(log_panel)
        self.refresh_log()
        self.update_assessment(announce=False)
        Clock.schedule_interval(self.tick, 0.2)
        self.inset_event = Clock.schedule_interval(self.apply_system_bar_insets, 0.1)
        return root

    @property
    def running(self):
        return self.start_time is not None

    def toggle(self, *_):
        if self.running:
            duration = time.monotonic() - self.start_time
            self.log.add(self.start_dt, duration, self.intensity)
            self.start_time = self.start_dt = None
            self.timer_label.text = format_duration(0)
            self.toggle_btn.text = "START"
            self.toggle_btn.background_color = GREEN
            self.refresh_log()
            self.update_assessment(announce=True)
        else:
            self.start_time = time.monotonic()
            self.start_dt = datetime.now()
            self.toggle_btn.text = "STOP"
            self.toggle_btn.background_color = RED

    def change_intensity(self, delta):
        self.intensity = max(MIN_INTENSITY, min(MAX_INTENSITY, self.intensity + delta))
        self.update_intensity_label()

    def update_intensity_label(self):
        self.intensity_label.text = f"Intensity: {self.intensity}"

    def undo_last(self, *_):
        self.log.remove_last()
        self.refresh_log()
        self.update_assessment(announce=False)

    def confirm_clear(self, *_):
        if not self.log.entries:
            return
        content = BoxLayout(orientation="vertical", padding=dp(12), spacing=dp(12))
        content.add_widget(Label(text="Delete ALL logged contractions?", font_size=sp(22)))
        buttons = BoxLayout(size_hint_y=None, height=dp(56), spacing=dp(12))
        cancel = Button(text="Cancel", font_size=sp(20))
        confirm = Button(
            text="Delete all", font_size=sp(20), background_normal="", background_color=RED
        )
        buttons.add_widget(cancel)
        buttons.add_widget(confirm)
        content.add_widget(buttons)
        popup = Popup(
            title="Clear log", content=content, size_hint=(0.85, None), height=dp(220),
            auto_dismiss=False,
        )
        cancel.bind(on_release=popup.dismiss)
        confirm.bind(on_release=lambda *_: self.clear_log(popup))
        popup.open()

    def clear_log(self, popup):
        self.log.clear()
        self.refresh_log()
        self.update_assessment(announce=False)
        popup.dismiss()

    def update_assessment(self, announce):
        """Track the recommendation level; pop up an alert whenever it changes after a stop."""
        result = assess(self.log.entries)
        key = result.key if result else None
        self.current_result = result or NO_DATA
        self.status_btn.background_color = LEVEL_COLORS[self.current_result.level]
        if announce and result and key != self.alert_key:
            self.show_alert(result)
        self.alert_key = key

    def show_alert(self, result):
        text_color = (0, 0, 0, 1) if result.level == "yellow" else (1, 1, 1, 1)
        content = BoxLayout(orientation="vertical", padding=dp(12), spacing=dp(8))
        with content.canvas.before:
            Color(*LEVEL_COLORS[result.level])
            bg = RoundedRectangle(radius=[dp(8)])

        def update_bg(*_):
            bg.pos, bg.size = content.pos, content.size

        content.bind(pos=update_bg, size=update_bg)
        content.add_widget(
            LeftLabel(text=result.title, font_size=sp(24), bold=True, color=text_color,
                      size_hint_y=None, height=dp(72))
        )
        content.add_widget(
            LeftLabel(text=result.message, font_size=sp(18), color=text_color, valign="top")
        )
        ok = Button(text="OK", font_size=sp(20), size_hint_y=None, height=dp(48))
        content.add_widget(ok)
        popup = Popup(
            title="Contraction status", content=content, size_hint=(0.94, None),
            height=dp(380), separator_color=LEVEL_COLORS[result.level],
        )
        ok.bind(on_release=popup.dismiss)
        popup.open()

    def ask_ai(self, *_):
        if not self.log.entries:
            self.show_ai_answer("Log at least one contraction first.")
            return
        if not os.path.exists(os.path.join(self.user_data_dir, CONSENT_FILE_NAME)):
            self.show_consent()
            return
        # a key saved in the app's private storage wins over a bundled/dev one
        api_key = load_api_key([self.user_data_dir, os.path.dirname(os.path.abspath(__file__))])
        if not api_key:
            self.show_key_dialog()
            return
        prompt = build_prompt(self.log, self.current_result)
        answer_label = self.show_ai_answer("Asking Gemini...", key_button=True)

        def worker():
            try:
                text = ask_gemini(prompt, api_key)
            except Exception as e:
                text = str(e)
            Clock.schedule_once(lambda _dt: setattr(answer_label, "text", text))

        threading.Thread(target=worker, daemon=True).start()

    def show_consent(self):
        """One-time notice that the log leaves the phone; Ask AI continues once accepted."""
        content = BoxLayout(orientation="vertical", padding=dp(12), spacing=dp(12))
        content.add_widget(
            LeftLabel(
                text="Ask AI sends your contraction log to Google's Gemini service, using your own "
                "API key, only when you press the button.\n\nThe answer is informational only and "
                "is not medical advice. Contact your midwife or hospital if unsure.",
                font_size=sp(17), valign="top",
            )
        )
        buttons = BoxLayout(size_hint_y=None, height=dp(52), spacing=dp(12))
        cancel = Button(text="Cancel", font_size=sp(18))
        agree = Button(text="I agree", font_size=sp(18))
        buttons.add_widget(cancel)
        buttons.add_widget(agree)
        content.add_widget(buttons)
        popup = Popup(title="Before you continue", content=content, size_hint=(0.94, None),
                      height=dp(360), auto_dismiss=False)

        def accept(*_):
            with open(os.path.join(self.user_data_dir, CONSENT_FILE_NAME), "w") as f:
                f.write("1")
            popup.dismiss()
            self.ask_ai()

        cancel.bind(on_release=popup.dismiss)
        agree.bind(on_release=accept)
        popup.open()

    def show_key_dialog(self, *_):
        """Guide the user to get and save their own Gemini API key (stored only on this device).

        Get key -> copy it in the browser -> return to the app: the key is picked up from the
        clipboard automatically.
        """
        content = BoxLayout(orientation="vertical", padding=dp(12), spacing=dp(10))
        content.add_widget(
            LeftLabel(
                text="1. Tap \"Get free key\" and copy the key Google shows you.\n"
                "2. Come back here: it is picked up automatically.\n"
                "The key is stored only on this phone.",
                font_size=sp(16), valign="top",
            )
        )
        get_key = Button(text="Get free key", font_size=sp(18), size_hint_y=None, height=dp(52))
        content.add_widget(get_key)
        field_row = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(8))
        field = TextInput(multiline=False, hint_text="or paste it here", font_size=sp(16),
                          write_tab=False)
        paste = Button(text="Paste", font_size=sp(16), size_hint_x=None, width=dp(80))
        field_row.add_widget(field)
        field_row.add_widget(paste)
        content.add_widget(field_row)
        buttons = BoxLayout(size_hint_y=None, height=dp(52), spacing=dp(12))
        cancel = Button(text="Cancel", font_size=sp(18))
        save = Button(text="Save", font_size=sp(18))
        buttons.add_widget(cancel)
        buttons.add_widget(save)
        content.add_widget(buttons)
        popup = Popup(title="Gemini API key", content=content, size_hint=(0.94, None),
                      height=dp(370), auto_dismiss=False)

        def store(*_):
            key = field.text.strip()
            if not key:
                return
            save_api_key(self.user_data_dir, key)
            popup.dismiss()
            self.ask_ai()

        def from_clipboard(auto):
            text = (Clipboard.paste() or "").strip()
            if auto and not looks_like_api_key(text):
                return
            field.text = text
            if auto:
                store()

        get_key.bind(on_release=lambda *_: open_url(KEY_PAGE_URL))
        paste.bind(on_release=lambda *_: from_clipboard(auto=False))
        cancel.bind(on_release=popup.dismiss)
        save.bind(on_release=store)
        self.on_resume_hook = lambda: from_clipboard(auto=True)
        popup.bind(on_dismiss=lambda *_: setattr(self, "on_resume_hook", None))
        popup.open()

    def on_pause(self):
        return True  # keep the app alive while the user fetches the key in the browser

    def on_resume(self):
        if self.on_resume_hook:
            # the clipboard is only readable once the app has regained focus
            Clock.schedule_once(lambda _dt: self.on_resume_hook and self.on_resume_hook(), 0.5)

    def show_ai_answer(self, text, key_button=False):
        """Open a scrollable popup with the text and return its label so it can be updated."""
        content = BoxLayout(orientation="vertical", padding=dp(12), spacing=dp(8))
        scroll = ScrollView()
        label = Label(text=text, font_size=sp(18), size_hint_y=None, halign="left", valign="top")
        label.bind(
            width=lambda _inst, w: setattr(label, "text_size", (w, None)),
            texture_size=lambda _inst, size: setattr(label, "height", size[1]),
        )
        scroll.add_widget(label)
        content.add_widget(scroll)
        buttons = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(8))
        change_key = Button(text="Change key", font_size=sp(16))
        ok = Button(text="OK", font_size=sp(20))
        if key_button:
            buttons.add_widget(change_key)
        buttons.add_widget(ok)
        content.add_widget(buttons)
        popup = Popup(title="Gemini analysis (informational only)", content=content,
                      size_hint=(0.94, 0.8))

        def change(*_):
            popup.dismiss()
            self.show_key_dialog()

        change_key.bind(on_release=change)
        ok.bind(on_release=popup.dismiss)
        popup.open()
        return label

    def tick(self, _dt):
        if self.running:
            self.timer_label.text = format_duration(time.monotonic() - self.start_time)

    def refresh_log(self):
        rows = zip(self.log.entries, self.log.intervals())
        self.rv.data = [
            {
                "ts": ts[5:],
                "dur": format_duration(dur),
                "inten": str(inten),
                "freq": "--" if interval is None else format_duration(interval),
                "size_hint_y": None,
                "height": dp(40),
            }
            for (ts, dur, inten), interval in reversed(list(rows))
        ]


if __name__ == "__main__":
    ContractionApp().run()
