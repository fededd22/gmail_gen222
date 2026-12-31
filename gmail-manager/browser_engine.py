#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Automation engine: Gmail signup, inbox reading and sending via Playwright."""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import shutil
import string
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

from playwright.async_api import async_playwright

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SIGNUP_URL = (
    "https://accounts.google.com/signup/v2/createaccount"
    "?flowName=GlifWebSignIn&flowEntry=SignUp"
)
MAIL_URL = "https://mail.google.com/mail/u/0/"
AI_STUDIO_URL = "https://aistudio.google.com/"

FIRST_NAMES = [
    "james", "michael", "david", "daniel", "chris", "kevin", "brian", "jason",
    "ryan", "tyler", "noah", "ethan", "logan", "lucas", "mason", "carter",
    "emily", "sarah", "ashley", "jessica", "lauren", "megan", "hannah", "olivia",
    "emma", "sophia", "grace", "chloe", "natalie", "brooke", "morgan", "kayla",
]
LAST_NAMES = [
    "smith", "johnson", "williams", "brown", "jones", "miller", "davis", "wilson",
    "moore", "taylor", "anderson", "thomas", "jackson", "white", "harris", "martin",
    "thompson", "garcia", "martinez", "robinson", "clark", "lewis", "walker", "young",
    "allen", "king", "wright", "scott", "green", "baker", "adams", "nelson",
]


class EngineError(Exception):
    """Raised when the browser flow cannot continue."""


# --------------------------------------------------------------------------
# Jobs (one signup per job, tracked live for the UI)
# --------------------------------------------------------------------------

@dataclass
class Job:
    id: str
    cfg: Dict[str, Any]
    state: str = "queued"          # queued | running | waiting_phone | waiting_code | done | error
    step: str = "في الانتظار"
    steps: List[Dict[str, Any]] = field(default_factory=list)
    error: str = ""
    result: Dict[str, Any] = field(default_factory=dict)
    shot: str = ""
    created: float = field(default_factory=time.time)
    input_event: threading.Event = field(default_factory=threading.Event)
    input_data: Dict[str, str] = field(default_factory=dict)
    done_event: threading.Event = field(default_factory=threading.Event)

    def log(self, text: str) -> None:
        self.step = text
        self.steps.append({"t": time.time(), "text": text})

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state,
            "step": self.step,
            "steps": self.steps[-60:],
            "error": self.error,
            "result": self.result,
            "has_shot": bool(self.shot),
            "cfg": {
                "first": self.cfg.get("first", ""),
                "last": self.cfg.get("last", ""),
                "username": self.cfg.get("username", ""),
                "email": self.cfg.get("email", ""),
            },
        }


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def gen_username(first: str, last: str) -> str:
    patterns = [
        f"{first}.{last}",
        f"{first}{last}",
        f"{first}.{last}{random.randint(10, 999)}",
        f"{first}{last}{random.randint(10, 9999)}",
        f"{first}_{last}{random.randint(1, 99)}",
        f"{first}{last[0]}{random.randint(100, 9999)}",
        f"{first}.{last}{random.randint(1960, 2005)}",
        f"{last}.{first}{random.randint(10, 99)}",
    ]
    base = random.choice(patterns).lower()
    base = re.sub(r"[^a-z0-9._]", "", base)
    while len(base) < 6:
        base += random.choice(string.digits)
    return base[:30]


def gen_password() -> str:
    return (
        random.choice(string.ascii_uppercase)
        + "".join(random.choices(string.ascii_letters + string.digits, k=10))
        + random.choice("@#$%&!")
        + str(random.randint(10, 99))
    )


def make_candidate(cfg: Dict[str, Any]) -> Dict[str, str]:
    first = (cfg.get("first") or random.choice(FIRST_NAMES)).strip().lower()
    last = (cfg.get("last") or random.choice(LAST_NAMES)).strip().lower()
    first = re.sub(r"[^a-z]", "", first) or random.choice(FIRST_NAMES)
    last = re.sub(r"[^a-z]", "", last) or random.choice(LAST_NAMES)
    username = (cfg.get("username") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9._]{6,30}", username or ""):
        username = gen_username(first, last)
    password = (cfg.get("password") or "").strip() or gen_password()
    return {
        "first": first.capitalize(),
        "last": last.capitalize(),
        "username": username,
        "password": password,
        "email": f"{username}@gmail.com",
    }


def _http_json(url: str, key: str, timeout: int = 30) -> Any:
    req = urlrequest.Request(
        url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}
    )
    with urlrequest.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


class FiveSim:
    BASE = "https://5sim.net/v1"

    def __init__(self, key: str, country: str = "usa", operator: str = "any"):
        self.key = key
        self.country = country or "usa"
        self.operator = operator or "any"

    def buy(self):
        data = _http_json(
            f"{self.BASE}/user/buy/activation/{self.country}/{self.operator}/google",
            self.key,
        )
        number = str(data.get("phone", "")).lstrip("+")
        if not number:
            raise EngineError(f"no number available: {data}")
        return number, str(data["id"])

    def wait_code(self, activation_id: str, timeout: int = 240) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data = _http_json(f"{self.BASE}/user/check/{activation_id}", self.key)
            except Exception:
                data = {}
            for sms in data.get("sms") or []:
                m = re.search(r"\d{4,8}", str(sms.get("text", "")))
                if m:
                    return m.group(0)
            time.sleep(5)
        raise EngineError("لم يصل كود التحقق من المزود")

    def finish(self, activation_id: str) -> None:
        try:
            _http_json(f"{self.BASE}/user/finish/{activation_id}", self.key, timeout=15)
        except Exception:
            pass

    def cancel(self, activation_id: str) -> None:
        try:
            _http_json(f"{self.BASE}/user/cancel/{activation_id}", self.key, timeout=15)
        except Exception:
            pass


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------

class Engine:
    def __init__(self, data_dir: Path, settings: Optional[Callable[[], Dict[str, str]]] = None):
        self.data = Path(data_dir)
        (self.data / "profiles").mkdir(parents=True, exist_ok=True)
        (self.data / "screens").mkdir(parents=True, exist_ok=True)
        self._settings = settings or (lambda: {})

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._thread_main, daemon=True)
        self._thread.start()

        self._pw = None
        self._browser = None
        self._lock: Optional[asyncio.Lock] = None
        self._active: Optional[tuple] = None
        self.call(self._setup(), timeout=30)

    # -- loop plumbing -----------------------------------------------------
    def _thread_main(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    async def _setup(self) -> None:
        self._lock = asyncio.Lock()

    def call(self, coro, timeout: float = 300):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout)

    def spawn(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    # -- browser lifecycle -------------------------------------------------
    def _headless(self) -> bool:
        s = self._settings()
        return str(s.get("headless", "1")) not in ("0", "false", "False")

    async def _ensure_browser(self):
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        if self._pw is None:
            self._pw = await async_playwright().start()
        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ]
        try:
            self._browser = await self._pw.chromium.launch(
                headless=self._headless(), args=args
            )
        except Exception:
            exe = None
            for cand in (
                os.environ.get("CHROMIUM_PATH"),
                shutil.which("chromium"),
                shutil.which("chromium-browser"),
                shutil.which("google-chrome"),
            ):
                if cand and os.path.exists(cand):
                    exe = cand
                    break
            if not exe:
                raise
            self._browser = await self._pw.chromium.launch(
                headless=self._headless(), args=args, executable_path=exe
            )
        return self._browser

    def _proxy(self) -> Optional[Dict[str, str]]:
        raw = (self._settings().get("proxy") or "").strip()
        if not raw:
            raw = (os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "").strip()
        if not raw:
            return None
        try:
            from urllib.parse import urlparse, unquote

            u = urlparse(raw if "://" in raw else "http://" + raw)
            if not u.hostname:
                return None
            server = f"{u.scheme or 'http'}://{u.hostname}"
            if u.port:
                server += f":{u.port}"
            out: Dict[str, str] = {"server": server}
            if u.username:
                out["username"] = unquote(u.username)
            if u.password:
                out["password"] = unquote(u.password)
            return out
        except Exception:
            return None

    async def _new_context(self, state_file: Optional[Path] = None):
        browser = await self._ensure_browser()
        kwargs: Dict[str, Any] = {
            "locale": "en-US",
            "timezone_id": "America/New_York",
            "viewport": {"width": 1280, "height": 900},
            "user_agent": UA,
        }
        if self._proxy():
            kwargs["proxy"] = self._proxy()
        if state_file and state_file.exists():
            kwargs["storage_state"] = str(state_file)
        return await browser.new_context(**kwargs)

    def _state_path(self, email: str) -> Path:
        safe = re.sub(r"[^a-z0-9._@-]", "_", email.lower())
        return self.data / "profiles" / f"{safe}.json"

    async def _save_state(self, email: str, ctx) -> None:
        try:
            await ctx.storage_state(path=str(self._state_path(email)))
        except Exception:
            pass

    async def _close_active(self) -> None:
        if self._active:
            _, ctx, _ = self._active
            self._active = None
            try:
                await ctx.close()
            except Exception:
                pass

    # -- page helpers ------------------------------------------------------
    @staticmethod
    async def _first_visible(page, selectors, timeout_ms: int = 5000):
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            for sel in selectors:
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        return loc
                except Exception:
                    continue
            await page.wait_for_timeout(300)
        return None

    @staticmethod
    async def _fill(page, selectors, value, timeout_ms: int = 6000) -> bool:
        box = await Engine._first_visible(page, selectors, timeout_ms)
        if box is None:
            return False
        try:
            await box.click()
            await box.fill(str(value))
            return True
        except Exception:
            try:
                await box.fill(str(value))
                return True
            except Exception:
                return False

    @staticmethod
    async def _click_next(page) -> bool:
        btn = await Engine._first_visible(
            page,
            [
                "#accountDetailsNext button",
                "button:has-text('Next')",
                "#next",
                "div[role='button']:has-text('Next')",
                "button[jsname='V67aGc']",
                "button:has-text('التالي')",
            ],
            timeout_ms=8000,
        )
        if btn is None:
            return False
        try:
            await btn.click()
            await page.wait_for_timeout(2200)
            return True
        except Exception:
            return False

    @staticmethod
    async def _click_text(page, texts: List[str], timeout_ms: int = 2000) -> bool:
        for text in texts:
            try:
                loc = page.get_by_role("button", name=text)
                if await loc.count():
                    first = loc.first
                    if await first.is_visible():
                        await first.click()
                        return True
            except Exception:
                pass
            try:
                loc = page.locator(f"text={text}").first
                if await loc.count() and await loc.is_visible():
                    await loc.click()
                    return True
            except Exception:
                pass
            await page.wait_for_timeout(120)
        return False

    async def _snap(self, target: Any, page) -> Optional[str]:
        """Save a screenshot; target may be a Job or a plain name string."""
        try:
            name = f"{int(time.time() * 1000)}_{random.randint(100, 999)}.png"
            path = self.data / "screens" / name
            await page.screenshot(path=str(path), full_page=False)
            if isinstance(target, Job):
                target.shot = name
            return name
        except Exception:
            return None

    # ------------------------------------------------------------------
    # Signup
    # ------------------------------------------------------------------
    def start_signup(self, job: Job, on_done: Callable[[Job], None]) -> None:
        async def runner():
            try:
                await self._run_signup(job)
                job.state = "done"
                job.log("تم إنشاء الحساب بنجاح")
                job.result["email"] = job.cfg["email"]
            except EngineError as e:
                job.state = "error"
                job.error = str(e)
                job.log(f"توقف: {e}")
            except Exception as e:  # noqa: BLE001
                job.state = "error"
                name = type(e).__name__
                if "Timeout" in name:
                    job.error = "انتهت مدة تحميل الصفحة — راجع الاتصال بالإنترنت / البروكسي"
                else:
                    job.error = f"خطأ غير متوقع: {name}"
                job.log("توقف التنفيذ بسبب خطأ")
            finally:
                try:
                    on_done(job)
                finally:
                    job.done_event.set()

        return self.spawn(runner())

    async def _ask(self, job: Job, kind: str, prompt: str) -> str:
        job.state = f"waiting_{kind}"
        job.log(prompt)
        while not job.input_event.is_set():
            await asyncio.sleep(0.4)
        job.input_event.clear()
        value = (job.input_data.get(kind) or "").strip()
        job.state = "running"
        job.log("تم استلام البيانات منك، أكمل…")
        return value

    async def _run_signup(self, job: Job) -> None:
        cfg = job.cfg
        cand = make_candidate(cfg)
        job.cfg.update(cand)

        async with self._lock:
            ctx = await self._new_context()
            page = await ctx.new_page()
            try:
                await self._do_signup(job, page, cand, ctx)
                await self._save_state(cand["email"], ctx)
            finally:
                try:
                    await ctx.close()
                except Exception:
                    pass

    async def _do_signup(self, job: Job, page, cand: Dict[str, str], ctx) -> None:
        job.state = "running"
        job.log("فتح صفحة إنشاء حساب Google")
        await page.goto(SIGNUP_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(2500)
        await self._click_text(page, ["Accept all", "I agree", "Accept"])
        await page.wait_for_timeout(800)

        first, last = cand["first"], cand["last"]
        username, password = cand["username"], cand["password"]
        phone_done = False
        idle = 0
        activation_id: Optional[str] = None
        sms: Optional[FiveSim] = None

        for _ in range(40):
            await self._snap(job, page)
            try:
                body = (await page.locator("body").inner_text(timeout=6000)).lower()
            except Exception:
                body = ""
            url = page.url

            if "this phone number cannot be used" in body or "not be used for verification" in body:
                raise EngineError("جوجل رفض رقم الهاتف ده — جرّب رقم تاني")

            if any(k in body for k in ("couldn't verify", "try again later", "unusual traffic")):
                raise EngineError("جوجل أوقف المحاولة (تحقق أمني/ترافيك غريب) — جرّب لاحقاً")

            # 1) name step
            box = await self._first_visible(page, ["input[name='firstName']", "#firstName"], 1200)
            if box:
                await box.fill(first)
                await self._fill(page, ["input[name='lastName']", "#lastName"], last)
                await self._click_next(page)
                await page.wait_for_timeout(2500)
                idle = 0
                continue

            # 2) birthday + gender
            day_box = await self._first_visible(page, ["#day", "input[aria-label*='Day']"], 1200)
            if day_box:
                month = await self._first_visible(
                    page, ["#month", "select[aria-label*='Month']"], 1500
                )
                if month:
                    try:
                        await month.select_option(index=random.randint(1, 12))
                    except Exception:
                        pass
                try:
                    await day_box.fill(str(random.randint(1, 28)))
                except Exception:
                    pass
                await self._fill(
                    page, ["#year", "input[aria-label*='Year']"], str(random.randint(1988, 2000))
                )
                gender = await self._first_visible(
                    page, ["select#gender", "select[aria-label*='Gender']", "#gender"], 1200
                )
                if gender:
                    try:
                        await gender.select_option(index=random.randint(1, 2))
                    except Exception:
                        pass
                await self._click_next(page)
                await page.wait_for_timeout(2500)
                idle = 0
                continue

            # 3) username
            ubox = await self._first_visible(
                page, ["input[name='Username']", "#username", "input[name='username']"], 1200
            )
            if ubox:
                try:
                    await ubox.click()
                    await ubox.fill(username)
                except Exception:
                    pass
                await self._click_next(page)
                await page.wait_for_timeout(2500)
                body2 = (await page.locator("body").inner_text(timeout=5000)).lower()
                if "taken" in body2 or "already in use" in body2:
                    username = gen_username(first, last)
                    job.log("اسم المستخدم محجوز، نجرب اسم تاني…")
                    try:
                        await ubox.click()
                        await ubox.fill(username)
                        await self._click_next(page)
                        await page.wait_for_timeout(2500)
                    except Exception:
                        pass
                job.cfg["username"] = username
                job.cfg["email"] = f"{username}@gmail.com"
                idle = 0
                continue

            # 4) password
            pbox = await self._first_visible(
                page, ["input[name='Passwd']", "#passwd", "input[type='password']"], 1200
            )
            if pbox:
                try:
                    await pbox.click()
                    await pbox.fill(password)
                except Exception:
                    pass
                await self._fill(
                    page,
                    ["input[name='ConfirmPasswd']", "#confirm-passwd"],
                    password,
                    timeout_ms=1500,
                )
                await self._click_next(page)
                await page.wait_for_timeout(3000)
                idle = 0
                continue

            # 5) phone number
            phbox = await self._first_visible(
                page, ["input[type='tel']", "#phoneNumberId", "input[aria-label*='Phone']"], 1200
            )
            if phbox and not phone_done:
                mode = (cfg.get("phone_mode") or "manual").lower()
                phone_number = (cfg.get("phone") or "").strip()
                if mode == "5sim":
                    sms = FiveSim(
                        cfg.get("sms_key") or self._settings().get("sms_key", ""),
                        cfg.get("sms_country") or self._settings().get("sms_country", "usa"),
                        cfg.get("sms_operator") or self._settings().get("sms_operator", "any"),
                    )
                    job.log("شراء رقم من مزوّد الرسائل…")
                    try:
                        phone_number, activation_id = sms.buy()
                    except Exception as e:  # noqa: BLE001
                        raise EngineError(f"تعذر شراء رقم: {e}") from e
                elif not phone_number:
                    phone_number = await self._ask(
                        job, "phone", "محتاج رقم الهاتف للتحقق — اكتبه في الخانة"
                    )

                try:
                    await phbox.click()
                    await phbox.fill(phone_number)
                except Exception as e:  # noqa: BLE001
                    if sms and activation_id:
                        sms.cancel(activation_id)
                    raise EngineError("تعذر إدخال رقم الهاتف") from e

                await self._click_next(page)
                await page.wait_for_timeout(3000)

                # code field
                codebox = await self._first_visible(
                    page,
                    [
                        "input[name='code']",
                        "#code",
                        "input[aria-label*='code']",
                        "input[type='tel']",
                    ],
                    9000,
                )
                if codebox is None:
                    await self._snap(job, page)
                    raise EngineError("الصفحة لم تطلب كود التحقق — راجع صورة الشاشة")

                if activation_id and sms:
                    job.log("في انتظار كود التحقق من المزود…")
                    code = await asyncio.to_thread(sms.wait_code, activation_id, 240)
                else:
                    code = await self._ask(
                        job, "code", "اكتب كود التحقق اللي وصلك على الرقم"
                    )

                try:
                    await codebox.click()
                    await codebox.fill(code)
                except Exception:
                    pass
                await self._click_next(page)
                await page.wait_for_timeout(3500)

                if activation_id and sms:
                    await asyncio.to_thread(sms.finish, activation_id)
                    activation_id = None

                phone_done = True
                idle = 0
                continue

            # 6) generic consent / skip screens
            if await self._click_text(
                page, ["I agree", "I understand", "Agree", "Skip", "Not now", "Done", "Confirm"]
            ):
                await page.wait_for_timeout(2500)
                idle = 0
                continue

            # 7) finished?
            if "myaccount.google.com" in url and "signin" not in url:
                break

            idle += 1
            if idle > 6:
                await self._snap(job, page)
                raise EngineError("الشاشة توقفت عند خطوة غير متوقعة — راجع صورة الشاشة")

            await page.wait_for_timeout(1500)

        # verify by opening the inbox
        job.log("الحساب اتعمل — بجرّب أفتح البريد للتأكيد")
        await page.goto(MAIL_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(4000)
        if "accounts.google.com" in page.url:
            await self._snap(job, page)
            raise EngineError("الحساب اتفتح لكن جوجل طلب تسجيل دخول/تحقق إضافي")

        result = {
            "email": cand["email"],
            "password": password,
            "first": cand["first"],
            "last": cand["last"],
        }

        # optional AI Studio check (keeps original script behaviour)
        try:
            await page.goto(AI_STUDIO_URL, wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(3000)
            result["ai_studio_ok"] = "accounts.google.com" not in page.url
        except Exception:
            result["ai_studio_ok"] = None

        job.result = result
        await self._snap(job, page)

    # ------------------------------------------------------------------
    # Inbox / send
    # ------------------------------------------------------------------
    async def _session(self, account: Dict[str, str]):
        email = account["email"]
        password = account["password"]
        if self._active and self._active[0] == email:
            return self._active[1], self._active[2]

        await self._close_active()
        ctx = await self._new_context(self._state_path(email))
        page = await ctx.new_page()
        self._active = (email, ctx, page)

        await page.goto(MAIL_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3000)
        if "accounts.google.com" in page.url:
            await self._login(page, email, password)
            await self._save_state(email, ctx)
        return ctx, page

    async def _login(self, page, email: str, password: str) -> None:
        box = await self._first_visible(
            page, ["input[type='email']", "#identifierId"], timeout_ms=12000
        )
        if box is None:
            raise EngineError("تعذر العثور على خانة البريد في صفحة الدخول")
        await box.click()
        await box.fill(email)
        await self._click_next(page)
        await page.wait_for_timeout(3000)

        pbox = await self._first_visible(
            page, ["input[type='password']", "input[name='Passwd']"], timeout_ms=12000
        )
        if pbox is None:
            raise EngineError("تعذر العثور على خانة كلمة المرور (تحقق إضافي مطلوب)")
        await pbox.click()
        await pbox.fill(password)
        await self._click_next(page)
        await page.wait_for_timeout(5000)

        await page.goto(MAIL_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(3500)
        if "accounts.google.com" in page.url:
            raise EngineError(
                "جوجل طلب تحقق إضافي لهذا الحساب — افتح الحساب مرة وحلّ التحقق"
            )

    async def inbox(self, account: Dict[str, str], limit: int = 25) -> List[Dict[str, Any]]:
        async with self._lock:
            _, page = await self._session(account)
            await page.goto(MAIL_URL + "#inbox", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(4000)

            rows = page.locator("tr.zA")
            try:
                await rows.first.wait_for(timeout=15000)
            except Exception:
                body = (await page.locator("body").inner_text(timeout=5000)).lower()
                if "sign in" in body or "accounts.google.com" in page.url:
                    raise EngineError("الحساب مش مسجّل دخول — محتاج تحقق من جوجل")
                return []

            count = await rows.count()
            out: List[Dict[str, Any]] = []
            for i in range(min(count, limit)):
                row = rows.nth(i)
                sender = "؟"
                subject = "(بدون موضوع)"
                snippet = ""
                try:
                    sender = (await row.locator(".yW span").first.inner_text(timeout=2000)).strip()
                except Exception:
                    try:
                        sender = (await row.locator(".yX").first.inner_text(timeout=1500)).strip()
                    except Exception:
                        pass
                try:
                    subject = (await row.locator(".bog").first.inner_text(timeout=2000)).strip()
                except Exception:
                    pass
                try:
                    snippet = (await row.locator(".y2").first.inner_text(timeout=2000)).strip()
                except Exception:
                    pass
                cls = (await row.get_attribute("class")) or ""
                out.append(
                    {
                        "index": i + 1,
                        "unread": "zE" in cls,
                        "sender": sender,
                        "subject": subject,
                        "snippet": snippet,
                    }
                )
            return out

    async def read_message(self, account: Dict[str, str], index: int) -> Dict[str, Any]:
        async with self._lock:
            _, page = await self._session(account)
            if "#inbox" not in page.url:
                await page.goto(MAIL_URL + "#inbox", wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(4000)
            rows = page.locator("tr.zA")
            count = await rows.count()
            if index < 1 or index > count:
                raise EngineError(f"رقم رسالة غير صحيح (المتاح 1..{count})")
            row = rows.nth(index - 1)
            try:
                await row.click()
            except Exception as e:  # noqa: BLE001
                raise EngineError("تعذر فتح الرسالة") from e
            await page.wait_for_timeout(3000)

            subject = "(موضوع غير معروف)"
            sender = "(مرسل غير معروف)"
            body = ""
            try:
                subject = (await page.locator("h2.hP").first.inner_text(timeout=5000)).strip()
            except Exception:
                pass
            try:
                sender = (await page.locator("span.gD").first.inner_text(timeout=5000)).strip()
            except Exception:
                pass
            try:
                body = (await page.locator("div.a3s").first.inner_text(timeout=6000)).strip()
            except Exception:
                body = ""
            return {"sender": sender, "subject": subject, "body": body[:20000]}

    async def send(self, account: Dict[str, str], to: str, subject: str, body: str) -> Dict[str, Any]:
        async with self._lock:
            _, page = await self._session(account)
            await page.goto(MAIL_URL + "#inbox?compose=new", wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(4500)

            # recipient
            ok_to = await self._fill(
                page,
                [
                    "input[aria-label*='To recipients']",
                    "input[peoplekit-id]",
                    "textarea[name='to']",
                    "input[aria-label*='المستلمين']",
                ],
                to,
                timeout_ms=15000,
            )
            if not ok_to:
                await self._snap("send_" + account["email"], page)
                raise EngineError("تعذر العثور على خانة المستلم (To)")
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(1200)

            ok_subj = await self._fill(
                page, ["input[name='subjectbox']", "input[aria-label*='Subject']"], subject, 5000
            )
            if not ok_subj:
                raise EngineError("تعذر العثور على خانة الموضوع")

            body_box = await self._first_visible(
                page,
                [
                    "div[aria-label='Message Body']",
                    "div[role='textbox'][g_editable='true']",
                    "div[contenteditable='true']",
                ],
                timeout_ms=6000,
            )
            if body_box is None:
                raise EngineError("تعذر العثور على خانة نص الرسالة")
            await body_box.click()
            await body_box.type(body or " ", delay=5)
            await page.wait_for_timeout(800)

            send_btn = await self._first_visible(
                page,
                [
                    "div[role='button'][data-tooltip^='Send']",
                    "div[role='button'][aria-label*='Send']",
                    "div[role='button']:has-text('Send')",
                    "div[role='button']:has-text('إرسال')",
                ],
                timeout_ms=6000,
            )
            if send_btn is None:
                raise EngineError("تعذر العثور على زر الإرسال")
            await send_btn.click()
            await page.wait_for_timeout(3000)

            txt = (await page.locator("body").inner_text(timeout=5000)).lower()
            sent_ok = "message sent" in txt or "تم إرسال" in txt
            if not sent_ok:
                await self._snap("send_" + account["email"], page)
            return {"ok": sent_ok}

    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        try:
            self.spawn(self._shutdown_async())
        except Exception:
            pass

    async def _shutdown_async(self) -> None:
        await self._close_active()
        if self._browser:
            try:
                await self._browser.close()
            except Exception:
                pass
        if self._pw:
            try:
                await self._pw.stop()
            except Exception:
                pass
