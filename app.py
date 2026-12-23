#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot-hosting.net 自动续期脚本

浏览器引擎: Camoufox (基于 Playwright 的反检测 Firefox)
- 拟人化鼠标轨迹 (humanize=True)
- 本地有头运行, GitHub Actions 使用 Camoufox 内置虚拟屏幕 (headless="virtual")
- Turnstile 定位: 通过 frame 树穿透 closed shadow DOM + iframe 包围盒计算复选框坐标
"""

import os
import re
import sys
import time
import random
import requests
from camoufox.sync_api import Camoufox

# =====================================================================
#                          环境变量配置
# =====================================================================

EMAIL         = os.environ.get("EMAIL") or ""           # 邮箱必填，登录和通知使用
PASSWORD      = os.environ.get("PASSWORD") or ""        # 主用密码登录方式, 失败时才使用,必须填写
TG_CHAT_ID    = os.environ.get("TG_CHAT_ID") or ""      # TG chat id,不填写不通知，需和bot token一起填写生效
TG_BOT_TOKEN  = os.environ.get("TG_BOT_TOKEN") or ""    # TG bot token

BASE_URL = "https://bot-hosting.net"

IS_GITHUB_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"

# 代理: 有 PROXY_SERVER 即视为启用 (同时兼容旧开关 IS_PROXY)
PROXY_SERVER = os.environ.get("PROXY_SERVER", "").strip()
IS_PROXY = os.environ.get("IS_PROXY", "").strip().lower() == "true" or bool(PROXY_SERVER)
if IS_PROXY and not PROXY_SERVER:
    PROXY_SERVER = "http://127.0.0.1:1080"

# 浏览器模式: 本地默认有头; CI 用 Camoufox 内置虚拟屏幕
HEADLESS_OVERRIDE = os.environ.get("HEADLESS_MODE", "").strip()
if HEADLESS_OVERRIDE:
    HEADLESS_MODE = HEADLESS_OVERRIDE if HEADLESS_OVERRIDE == "virtual" else HEADLESS_OVERRIDE.lower() == "true"
else:
    _legacy_headless = os.environ.get("HEADLESS", "").strip()
    if _legacy_headless:
        HEADLESS_MODE = _legacy_headless.lower() == "true"
    else:
        HEADLESS_MODE = "virtual" if IS_GITHUB_ACTIONS else False

WAIT_TIMEOUT      = 15000
TURNSTILE_TIMEOUT = int(os.environ.get("TURNSTILE_TIMEOUT", "90"))

if not (EMAIL and PASSWORD):
    print("ℹ️ 未配置 EMAIL 和 PASSWORD,脚本终止。")
    sys.exit(1)

# =====================================================================
#                       通知 / 基础工具
# =====================================================================

# 发送tg通知
def send_telegram_message(message: str):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("⚠️ Telegram 未配置，跳过通知")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": message}, timeout=10)
        print("✅ Telegram 通知已发送")
    except Exception as e:
        print(f"❌ Telegram 发送失败: {e}")

# 通知格式
def format_notification(status: str, extra: str = "", error: str = "", expiry_date: str = "") -> str:
    local_time = time.gmtime(time.time() + 8 * 3600)
    now = time.strftime("%Y-%m-%d %H:%M:%S", local_time)
    if '@' in EMAIL:
        name, domain = EMAIL.split('@', 1)
        if len(name) > 4:
            masked_email = f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            masked_email = f"{name}@{domain}"
    else:
        masked_email = EMAIL[:2] + '****'

    lines = [
        "🇫🇮 Bot-hosting 续期通知",
        "",
        f"{status}",
        f"👤 登录账户: {masked_email}",
    ]
    if expiry_date:
        lines.append(f"📅 到期时间: {expiry_date}")
    if extra:
        lines.append(extra)
    if error:
        lines.append(f"⚠️ 错误信息: {error}")
    lines.append(f"⏱️ 登录时间: {now}")
    return "\n".join(lines)

# 异常截图
_SHOT_INDEX = [0]
def take_screenshot(page, step_name="snapshot"):
    try:
        _SHOT_INDEX[0] += 1
        ts = time.strftime("%H%M%S")
        filename = f"step_{_SHOT_INDEX[0]:02d}_{ts}_{step_name}.png"
        filename = re.sub(r'[<>:"/\\|?*]', '_', filename)
        page.screenshot(path=filename, full_page=True)
        print(f"📸 截图已保存: {filename}")
    except Exception as e:
        print(f"⚠️ 截图失败: {e}")

# =====================================================================
#                       Turnstile 处理
# =====================================================================

TURNSTILE_HINT = 'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'

TURNSTILE_TOKEN_JS = """
() => {
    try {
        if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
            let t = null;
            try { t = window.turnstile.getResponse(); } catch (e) {}
            if (t && t.length > 30) return t;
            for (let i = 0; i < 5; i++) {
                try { t = window.turnstile.getResponse(String(i)); } catch (e) { t = null; }
                if (t && t.length > 30) return t;
            }
        }
    } catch (e) {}
    const inputs = document.querySelectorAll(
        'input[name="cf-turnstile-response"], input[name="g-recaptcha-response"]'
    );
    for (const el of inputs) {
        if (el.value && el.value.length > 30) return el.value;
    }
    return null;
}
"""

def cf_frames(page):
    """返回页面中所有 Cloudflare 挑战 frame"""
    out = []
    try:
        for fr in page.frames:
            if "challenges.cloudflare.com" in (fr.url or ""):
                out.append(fr)
    except Exception:
        pass
    return out

def turnstile_token(page) -> str:
    """读取 Turnstile token (官方 JS 接口 或 表单隐藏域)，未通过时为空串"""
    try:
        val = page.evaluate(TURNSTILE_TOKEN_JS)
        return val if isinstance(val, str) and len(val) > 30 else ""
    except Exception:
        return ""

def turnstile_present(page) -> bool:
    try:
        if page.locator(TURNSTILE_HINT).count() > 0:
            return True
    except Exception:
        pass
    return bool(cf_frames(page))

# Turnstile 脚本异步渲染，轮询等待组件出现
def wait_turnstile_present(page, timeout=12) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if turnstile_present(page):
            return True
        time.sleep(1)
    return False

# Turnstile 定位失败时的现场诊断快照
def diag_turnstile_dom(page):
    try:
        snap = page.evaluate("""() => {
            const out = [];
            const ifr = document.querySelectorAll('iframe');
            out.push('top-doc iframes: ' + ifr.length);
            for (let i = 0; i < ifr.length; i++) {
                const r = ifr[i].getBoundingClientRect();
                out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height) +
                         ' src=' + (ifr[i].src || '').slice(0, 90));
            }
            const ts = document.querySelectorAll(
                '[class*="turnstile"], [id*="turnstile"], input[name="cf-turnstile-response"]');
            out.push('turnstile-ish elements: ' + ts.length);
            for (let j = 0; j < ts.length; j++) {
                const rr = ts[j].getBoundingClientRect();
                const cls = (typeof ts[j].className === 'string') ? ts[j].className : (ts[j].getAttribute('class') || '');
                out.push(' - ' + ts[j].tagName + ' class=' + cls +
                         ' w=' + Math.round(rr.width) + ' h=' + Math.round(rr.height));
            }
            out.push('window.turnstile=' + (typeof window.turnstile) + ' readyState=' + document.readyState);
            return out.join('\\n');
        }""")
        for line in str(snap or "").splitlines():
            print("   [diag] " + line)
    except Exception as e:
        print(f"   [diag] 快照失败: {e}")
    for fr in cf_frames(page):
        try:
            b = fr.frame_element().bounding_box()
        except Exception:
            b = None
        print(f"   [diag] cf-frame url={str(fr.url)[:80]} box={b}")

def _await_turnstile_ready(page, max_wait=20):
    """等待 Turnstile widget 完成初始化: CF iframe 包围盒连续两次一致才算就绪。
    太早点会撞上 CF 尚未就绪, 直接返回 'セキュリティチェックに失敗しました' 一类的失败。"""
    deadline = time.time() + max_wait
    last_box = None
    stable = 0
    while time.time() < deadline:
        box = None
        for fr in cf_frames(page):
            try:
                b = fr.frame_element().bounding_box()
            except Exception:
                b = None
            if b and b["width"] > 10 and b["height"] > 10:
                box = (b["x"], b["y"], b["width"], b["height"])
                break

        if box and box == last_box:
            stable += 1
            if stable >= 2:          # 连续两次测量一致 => 已稳定
                return box
        else:
            stable = 0
            last_box = box
        time.sleep(0.5)
    return last_box

def _human_warmup(page, box=None):
    """首点前的人类预热: 视口内随机移动 + 轻微滚动, 让 CF 采集到正常行为轨迹"""
    try:
        vp = page.viewport_size or {"width": 1920, "height": 1080}
        w, h = vp["width"], vp["height"]
        for _ in range(random.randint(2, 4)):
            page.mouse.move(
                random.uniform(0.15 * w, 0.85 * w),
                random.uniform(0.15 * h, 0.85 * h),
                steps=random.randint(5, 12),
            )
            time.sleep(random.uniform(0.15, 0.45))

        if box:
            # 缓慢靠近复选框附近 (但不点击)
            page.mouse.move(
                box[0] + random.uniform(-70, -25),
                box[1] + box[3] / 2 + random.uniform(-25, 25),
                steps=random.randint(8, 14),
            )
            time.sleep(random.uniform(0.3, 0.7))

        page.evaluate("(dy) => window.scrollBy(0, dy)", random.randint(40, 120))
        time.sleep(random.uniform(0.3, 0.8))
        page.evaluate("() => window.scrollTo(0, 0)")
        time.sleep(random.uniform(0.2, 0.6))
    except Exception:
        pass

def _click_turnstile_once(page):
    """尝试一次点击: ①CF frame 内复选框 ②iframe 包围盒 ③容器包围盒。返回点击信息来源与坐标"""
    # ① 直接进 CF frame 点复选框 (frame 树可穿透 closed shadow DOM)
    for fr in cf_frames(page):
        try:
            cb = fr.locator('input[type="checkbox"], .cb-lb, label').first
            if cb.count() > 0:
                box = cb.bounding_box()
                if box and box["width"] > 0:
                    x = box["x"] + box["width"] / 2 + random.uniform(-2, 2)
                    y = box["y"] + box["height"] / 2 + random.uniform(-2, 2)
                    page.mouse.move(x - random.uniform(20, 60), y + random.uniform(-15, 15))
                    time.sleep(random.uniform(0.1, 0.3))
                    page.mouse.move(x, y)
                    time.sleep(random.uniform(0.05, 0.2))
                    page.mouse.down()
                    time.sleep(random.uniform(0.06, 0.14))
                    page.mouse.up()
                    return ("frame-checkbox", x, y)
        except Exception:
            continue

    # ② iframe 包围盒: 复选框在左缘 +26 附近、垂直居中
    for fr in cf_frames(page):
        try:
            box = fr.frame_element().bounding_box()
            if box and box["width"] > 10:
                dx = max(14, min(40, random.gauss(26, 4)))
                dy = max(-8, min(8, random.gauss(0, 2.5)))
                x = box["x"] + dx
                y = box["y"] + box["height"] / 2 + dy
                page.mouse.move(x - random.uniform(20, 60), y + random.uniform(-15, 15))
                time.sleep(random.uniform(0.1, 0.3))
                page.mouse.move(x, y)
                time.sleep(random.uniform(0.05, 0.2))
                page.mouse.down()
                time.sleep(random.uniform(0.06, 0.14))
                page.mouse.up()
                return ("iframe-box", x, y)
        except Exception:
            continue

    # ③ 容器兜底 (#turnstile-widget 左缘 + 不可见内边距约 24 + 方块偏移 26)
    try:
        c = page.evaluate("""() => {
            const el = document.querySelector('#turnstile-widget');
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return [r.left, r.top, r.width, r.height];
        }""")
        if c:
            dx = max(40, min(66, random.gauss(52, 5)))
            x = c[0] + dx
            y = c[1] + c[3] / 2 + max(-8, min(8, random.gauss(0, 2.5)))
            page.mouse.move(x - random.uniform(20, 60), y + random.uniform(-15, 15))
            time.sleep(random.uniform(0.1, 0.3))
            page.mouse.move(x, y)
            time.sleep(random.uniform(0.05, 0.2))
            page.mouse.down()
            time.sleep(random.uniform(0.06, 0.14))
            page.mouse.up()
            return ("container", x, y)
    except Exception:
        pass

    return None

def solve_turnstile(page, timeout=TURNSTILE_TIMEOUT, tag="Turnstile", max_errors=2) -> bool:
    """解决 Cloudflare Turnstile。

    首次点击成功率优化:
    - 先等 widget 稳定就绪 (iframe 包围盒连续两次一致) 再动手
    - 首点前额外停留 + 人类预热动作, 让 CF 采到行为轨迹
    - 报错时仅做有限次尝试后快速失败, 交由上层决定是否重载页面
    """
    if turnstile_token(page):
        return True

    print(f"🛡️ {tag} 处理中...")
    start = time.time()
    last_click = 0.0
    clicks = 0
    errors = 0
    warmed = False

    while time.time() - start < timeout:
        if turnstile_token(page):
            print(f"✅ {tag}已通过(已获取 token)")
            return True

        # ---- 首点前的一次性就绪等待 + 预热 ----
        if clicks == 0 and not warmed:
            box = _await_turnstile_ready(page, max_wait=20)
            extra = random.uniform(4.0, 8.0)   # 给 CF 的 JS 充分初始化
            print(f"⏳ {tag} 已就绪, 预热 {extra:.1f}s 后首次点击...")
            time.sleep(extra)
            _human_warmup(page, box)
            warmed = True
            continue

        # ---- 报错处理: 有限次重置, 超过则快速失败 ----
        err = get_turnstile_error(page)
        if err:
            errors += 1
            if errors >= max_errors:
                print(f"⚠️ {tag} 连续报错 {errors} 次, 放弃本轮")
                return False
            print(f"⚠️ {tag} 报错: {err} → 重置组件重试 ({errors}/{max_errors})")
            reset_turnstile(page)
            last_click = 0.0
            time.sleep(random.uniform(2, 3))
            continue

        # 首次点击前只等 2 秒; 之后间隔 10 秒, 给 CF 充分判定时间
        interval = 2 if clicks == 0 else 10
        if time.time() - last_click < interval:
            time.sleep(0.5)
            continue

        try:
            page.evaluate("() => window.scrollTo(0, 0)")
            time.sleep(0.3)
            result = _click_turnstile_once(page)
            if result:
                src, x, y = result
                clicks += 1
                last_click = time.time()
                print(f"🎯 点击 {tag} 复选框 (第{clicks}次, {x:.0f},{y:.0f}, via {src})...")
                time.sleep(random.uniform(3, 5))
            else:
                time.sleep(1.5)
        except Exception as e:
            print(f"⚠️ 点击验证框异常: {e}")
            time.sleep(2)

    ok = bool(turnstile_token(page))
    print(f"{'✅' if ok else '❌'} {tag}{'已通过' if ok else '未通过'}")
    return ok

def get_turnstile_error(page):
    """读取 Turnstile widget 内的错误提示 (通过的 widget 不会有文本)"""
    try:
        loc = page.locator("#turnstile-error")
        if loc.count() > 0:
            txt = (loc.first.inner_text() or "").strip()
            if txt:
                return txt
    except Exception:
        pass
    for fr in cf_frames(page):
        try:
            txt = (fr.locator("body").inner_text() or "").strip()
        except Exception:
            continue
        if txt and ("fail" in txt.lower() or "error" in txt.lower() or "失敗" in txt):
            return txt[:120]
    return None

def reset_turnstile(page):
    try:
        page.evaluate("""() => {
            try {
                if (window.turnstile && typeof window.turnstile.reset === 'function') {
                    window.turnstile.reset();
                }
            } catch (e) {}
        }""")
    except Exception:
        pass

# =====================================================================
#                       页面通用操作
# =====================================================================

def _safe_click(page, locator, what="元素", timeout=WAIT_TIMEOUT) -> bool:
    """滚动 + 常规点击 → force 点击 → JS 直接触发"""
    try:
        locator.wait_for(state="attached", timeout=timeout)
        locator.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    try:
        locator.click(timeout=timeout)
        return True
    except Exception:
        pass
    try:
        locator.click(force=True, timeout=timeout)
        return True
    except Exception:
        pass
    try:
        handle = locator.element_handle(timeout=timeout)
        page.evaluate("el => el.click()", handle)
        return True
    except Exception as e:
        print(f"❌ 点击{what}失败: {type(e).__name__}: {str(e)[:120]}")
        return False

def _first_visible(page, selector):
    """返回第一个可见的 locator, 不存在则 None"""
    try:
        loc = page.locator(selector)
        for i in range(min(loc.count(), 5)):
            item = loc.nth(i)
            try:
                if item.is_visible():
                    return item
            except Exception:
                continue
    except Exception:
        pass
    return None

def _wait_email_step(page, timeout=WAIT_TIMEOUT) -> bool:
    """第 1 步: 等待邮箱输入框出现"""
    try:
        page.wait_for_selector('input[type="email"], input#email', timeout=timeout)
        return True
    except Exception:
        return False

def _wait_password_step(page, timeout=20000) -> bool:
    """第 2 步: 提交邮箱后等待密码框出现"""
    try:
        page.wait_for_selector('input[type="password"]', timeout=timeout)
        time.sleep(random.uniform(1.0, 2.0))
        return True
    except Exception:
        return False

def _refill_email_if_present(page, email):
    """第 2 步页面若仍显示邮箱框, 确保其值是正确邮箱"""
    try:
        loc = page.locator('input[type="email"], input#email')
        if loc.count() > 0 and loc.first.is_visible():
            cur = (loc.first.input_value() or "").strip()
            if cur.lower() != email.lower():
                loc.first.fill(email)
                time.sleep(random.uniform(0.5, 1.2))
    except Exception:
        pass

def _prime_turnstile(page):
    """预热重载: 首次加载后让 CF 先完整跑一遍挑战, 再整页重载。

    实测规律: 首次加载的 Turnstile 实例点击易被拒 ('セキュリティチェックに失敗しました'
    一类失败), 而整页重载后的实例首点即过。因此首次加载只用于让 CF 建立
    cookie/状态, 不在此页点击。重载后重新展开邮箱表单。"""
    appeared = False
    deadline = time.time() + 30
    while time.time() < deadline:
        if cf_frames(page):
            appeared = True
            break
        time.sleep(0.5)

    if appeared:
        print("ℹ️ 首屏 CF 挑战已出现, 停留后重载")
        time.sleep(random.uniform(2.0, 4.0))
    else:
        print("ℹ️ 未检测到首屏 CF iframe, 直接重载预热")

    print("🔄 预热重载页面 (让 CF 建立挑战状态)...")
    try:
        page.reload(wait_until="domcontentloaded", timeout=45000)
        page.wait_for_load_state("load", timeout=WAIT_TIMEOUT)
    except Exception as e:
        print(f"⚠️ 预热重载失败, 继续常规流程: {str(e)[:80]}")
        return False

    time.sleep(random.uniform(1.0, 2.0))
    # 重载后页面回到第 1 步 (只有邮箱框, 不需要额外点击展开)
    if not _wait_email_step(page):
        print("⚠️ 预热重载后未找到邮箱输入框, 继续常规流程")
        return False
    time.sleep(random.uniform(1.5, 3.0))
    return True

# =====================================================================
#                       日期 / 文本解析
# =====================================================================

# 获取当前出口ip
def get_current_ip(proxy_server: str = "") -> str:
    proxies = {"http": proxy_server, "https": proxy_server} if proxy_server else None
    try:
        response = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
        response.raise_for_status()
        return response.text.strip()
    except Exception as e:
        if proxies:
            # socks 代理未装 PySocks 时会失败, 退化为直连查询 (仅用于日志展示)
            response = requests.get("https://api.ip.sb/ip", timeout=15)
            response.raise_for_status()
            return response.text.strip()
        raise

# 时间格式化
def format_countdown(countdown_str: str) -> str:
    try:
        h, m, _ = countdown_str.split(':')
        h = int(h)
        m = int(m)
        if h > 0:
            return f"{h}h{m}min"
        else:
            return f"{m}min"
    except:
        return countdown_str

# 归一化日期为 YYYY/MM/DD
def normalize_date(date_str: str) -> str:
    parts = date_str.split('/')
    if len(parts) == 3:
        if len(parts[2]) == 4:   # MM/DD/YYYY
            return f"{parts[2]}/{int(parts[0]):02d}/{int(parts[1]):02d}"
        if len(parts[0]) == 4:   # YYYY/MM/DD
            return f"{parts[0]}/{int(parts[1]):02d}/{int(parts[2]):02d}"
    return date_str

# 获取过期日期
DATE_RE = r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"

def extract_expiry_date(page_source: str) -> str:
    patterns = [
        r"[Ee]xpires\s*[:\-]?\s*" + DATE_RE,   # 优先匹配包含 "Expires" 的
        DATE_RE,                                # 兜底匹配
    ]

    for pattern in patterns:
        match = re.search(pattern, page_source)
        if match:
            # match.group(1) 能准确拿到完整的日期字符串
            return normalize_date(match.group(1))

    return None

# 优先从 DOM 的 st-meta 元素提取到期日期 (不依赖页面语言)
def get_expiry_from_dom(page) -> str:
    loc = _first_visible(page, 'span.st-meta, .st-meta, [class*="st-meta"]')
    if loc:
        try:
            match = re.search(DATE_RE, loc.inner_text())
            if match:
                return normalize_date(match.group(1))
        except Exception:
            pass
    return None

def get_page_text(page) -> str:
    """正文文本 + 页面源码, 供日期/倒计时正则兜底"""
    try:
        text = page.inner_text("body")
    except Exception:
        text = ""
    try:
        source = page.content()
    except Exception:
        source = ""
    return text + "\n" + source

# =====================================================================
#                            主流程
# =====================================================================

RENEW_TEXT_RE = r"(?:Renew in|Renewal cooldown)"

def find_renew_button(page):
    """寻找外部续期按钮。

    返回 (locator, text): 按钮可用时 locator 非空; 冷却中时 text 为按钮文案。
    """
    candidates = [
        page.get_by_role("button", name=re.compile(r"renew free plan", re.I)),
        page.locator('button:has-text("Renew free plan")'),
        page.locator('[class*="btn btn-primary btn-sm"]'),
    ]
    for loc in candidates:
        try:
            if loc.count() == 0:
                continue
            item = loc.first
            if not item.is_visible():
                continue
            button_text = (item.inner_text() or "").strip()
        except Exception:
            continue
        if _button_is_cooldown(button_text):
            return (None, button_text)
        if "Renew" in button_text:
            return (item, button_text)
    return (None, None)

def _button_is_cooldown(button_text: str) -> bool:
    """"Renew in HH:MM:SS" / "Renewal cooldown HH:MM:SS" 都表示冷却中"""
    return re.search(RENEW_TEXT_RE + r"\s+(\d{1,2}:\d{2}:\d{2})", button_text, re.I) is not None

def main():
    print("#" * 25)
    print("   Bot-hosting 自动续期")
    print("#" * 25)

    if IS_PROXY:
        print(f"🔗 挂载代理: {PROXY_SERVER}")
    else:
        print("🍭 未使用代理，直连访问")

    launch_opts = {
        "headless": HEADLESS_MODE,
        "humanize": True,        # 拟人化鼠标轨迹
        "os": "windows",         # 指纹伪装为 Windows (CI 运行在 Linux)
        "locale": "en-US",
    }
    if IS_PROXY:
        launch_opts["proxy"] = {"server": PROXY_SERVER}
        # 有代理时按出口 IP 自动对齐时区/语言
        launch_opts["geoip"] = True

    cm = None
    page = None
    try:
        print(f"🚀 启动浏览器 (headless={HEADLESS_MODE}, humanize=True)...")
        cm = Camoufox(**launch_opts)
        browser = cm.__enter__()
        if hasattr(browser, "new_page"):
            page = browser.new_page()
        else:
            pages = browser.pages
            page = pages[0] if pages else browser.new_page()
        page.set_default_timeout(WAIT_TIMEOUT)
        page.on("dialog", lambda d: _safe_dialog(d))

        try:
            ip = get_current_ip(PROXY_SERVER if IS_PROXY else "")
            print(f"📍 当前出口IP: {ip}")
        except Exception as e:
            print(f"⚠️ 获取出口 IP 失败: {e}")

        login_ok = False

        # 账号密码登录（密码不过期，唯一登录方式；整段兜异常，失败只标记 login_ok=False 走统一失败通知）
        # bot-hosting 是两步登录: ① 只填邮箱 → ② 出现密码框 + Turnstile
        if EMAIL and PASSWORD:
            try:
                print(f"🌐 访问 {BASE_URL}/login")
                page.goto(f"{BASE_URL}/login", wait_until="domcontentloaded", timeout=60000)
                page.wait_for_load_state("load", timeout=WAIT_TIMEOUT)
                time.sleep(3)

                # 预热重载: 让 CF 先建立挑战状态再操作
                # 实测对照 (CI 51464053712 vs 51465239536): 有预热时两处 Turnstile 均首点通过;
                # 去掉预热后登录页 Turnstile 需重试到第 3 次才通过, 故保留此步骤。
                _prime_turnstile(page)

                # ---------- 第 1 步: 填邮箱并提交 ----------
                if not _wait_email_step(page):
                    raise RuntimeError("未找到邮箱输入框 (第1步)")
                print("📧 填写邮箱...")
                page.locator('input[type="email"]').first.fill(EMAIL)
                time.sleep(random.uniform(0.8, 1.8))
                print("🖱️ 提交邮箱 (Continue with email)")
                _safe_click(page, page.locator('button[type="submit"]').first, "邮箱提交按钮")

                # ---------- 第 2 步: 等密码框出现 ----------
                if not _wait_password_step(page):
                    take_screenshot(page, "password_step_missing")
                    raise RuntimeError("提交邮箱后未出现密码输入框 (第2步)")

                print("📧 确认邮箱...")
                _refill_email_if_present(page, EMAIL)

                # 密码步骤的 Turnstile
                if wait_turnstile_present(page):
                    if not solve_turnstile(page, timeout=TURNSTILE_TIMEOUT, tag="登录 Turnstile"):
                        print("❌ 登录界面的 Turnstile 验证失败")
                        take_screenshot(page, "turnstile_failed")
                else:
                    print("ℹ️ 未检测到 Turnstile")

                print("🔑 填写密码...")
                page.locator('input[type="password"]').first.fill(PASSWORD)
                time.sleep(random.uniform(1.5, 3.0))

                time.sleep(1)
                print("🖱️ 提交登录按钮")
                _safe_click(page, page.locator('button[type="submit"]').first, "登录按钮")
                time.sleep(6)  # 等待页面加载
                try:
                    page.wait_for_load_state("load", timeout=WAIT_TIMEOUT)
                except Exception:
                    pass

                # 若要求两步验证 (2FA), 记录并放弃本账号
                if "/login/2fa" in page.url:
                    print(f"⚠️ 账号开启了两步验证, 无法自动完成: {page.url}")
                    take_screenshot(page, "login_2fa_required")
                    raise RuntimeError("账号需要 2FA 验证")

                page.goto(f"{BASE_URL}/dash/billings", wait_until="domcontentloaded", timeout=60000)
                page.wait_for_load_state("load", timeout=WAIT_TIMEOUT)
                time.sleep(3)
                current_url = page.url
                try:
                    current_title = page.title()
                except Exception:
                    current_title = ""
                print(f"📝 当前URL: {current_url}, Title: {current_title}")

                if "/dash/billings" in current_url and "/login" not in current_url and "error=" not in current_url:
                    login_ok = True
                    print("✅ Password 登录成功,当前已到达账单页")
                else:
                    print(f"❌ Password 登录后仍未到达账单页，当前URL: {current_url}")
                    take_screenshot(page, "login_failed")
            except Exception as e:
                print(f"❌ Password 登录过程异常: {type(e).__name__}: {str(e)[:150]}")
                take_screenshot(page, "login_exception")

        if not login_ok:
            send_telegram_message(format_notification("❌ 登录失败", error="Password 登录失败"))
            return

        # 提取当前到期日期
        time.sleep(3)
        page_source = get_page_text(page)
        current_expiry = get_expiry_from_dom(page) or extract_expiry_date(page_source)
        if current_expiry:
            print(f"📅 当前到期日期: {current_expiry}")
        else:
            print("⚠️ 未能提取当前到期日期")

        # 寻找外部续期按钮
        outer_renew_button, button_text = find_renew_button(page)
        countdown_text = None
        if button_text and _button_is_cooldown(button_text):
            match = re.search(RENEW_TEXT_RE + r"\s+(\d{1,2}:\d{2}:\d{2})", button_text, re.I)
            if match:
                countdown_text = match.group(1)
                print(f"⏳ 续期冷却中, 未到续期时间: '{button_text}'")
        elif outer_renew_button is not None:
            print(f"✅ 续期按钮可用: '{button_text}'")

        # 点击外部续期按钮等待弹窗
        if outer_renew_button is not None:
            print("🔄 点击外部续期按钮，等待验证窗口...")
            time.sleep(2)
            if not _safe_click(page, outer_renew_button, "外部续期按钮"):
                send_telegram_message(format_notification("❌ 续期失败", error="点击外部续期按钮出错"))
                return
            time.sleep(15)  # 等待模态框加载，可能因网络因素加载慢

            # 处理弹窗中的 Turnstile
            turnstile_passed = True  # 未检测到 Turnstile 时视为无需验证
            if wait_turnstile_present(page):
                turnstile_passed = solve_turnstile(page, timeout=TURNSTILE_TIMEOUT, tag="续期 Turnstile")
                if not turnstile_passed:
                    print("❌ Turnstile 验证失败")
                    take_screenshot(page, "renew_turnstile_failed")
            else:
                print("ℹ️ 未检测到 Turnstile")

            if not turnstile_passed:
                print("❌ Turnstile 验证最终未通过，脚本退出")
                send_telegram_message(format_notification("❌ 续期失败", error="Turnstile 验证未通过"))
                return

            # 点击续期按钮
            print("⏳ 等待续期按钮可用并点击...")
            time.sleep(5)

            modal_button = page.locator('div[role="dialog"] button.btn-primary').first
            if _safe_click(page, modal_button, "续期按钮", timeout=8000):
                print("✅ 已点击续期按钮")
            else:
                print("续期按钮点击失败")

            print("⏳ 等待新的过期时间...")
            time.sleep(6)

            # 提取新的到期日期和倒计时
            new_page_text = get_page_text(page)
            new_expiry = get_expiry_from_dom(page) or extract_expiry_date(new_page_text)
            new_match = re.search(RENEW_TEXT_RE + r"\s+(\d{1,2}:\d{2}:\d{2})", new_page_text)
            if new_match:
                new_countdown = new_match.group(1)
                print(f"✅ 续期成功！新的倒计时: {new_countdown}")
                if new_expiry:
                    print(f"📅 新的到期日期: {new_expiry}")
                send_telegram_message(
                    format_notification(
                        "✅ 续期成功",
                        extra=f"⏱️ 可续期时间: {format_countdown(new_countdown)}后",
                        expiry_date=new_expiry or "（未获取到）"
                    )
                )
            else:
                if new_expiry and new_expiry != current_expiry:
                    print(f"✅ 续期成功，到期日期已更新为: {new_expiry}")
                    send_telegram_message(
                        format_notification(
                            "✅ 续期成功",
                            extra="到期日期已更新",
                            expiry_date=new_expiry
                        )
                    )
                else:
                    print("⚠️ 续期结果未知，到期日期未变化，请手动检查")
                    take_screenshot(page, "renew_uncertain")
                    send_telegram_message(
                        format_notification(
                            "⚠️ 续期可能未成功",
                            extra="请登录后台检查",
                            expiry_date=current_expiry or "（未获取到）"
                        )
                    )

        else:
            if countdown_text:
                friendly = format_countdown(countdown_text)
                print(f"⏳ 未到续期时间，倒计时: {countdown_text} ({friendly})")
                send_telegram_message(
                    format_notification(
                        "⏳ 未到续期时间",
                        extra=f"⏱️ 可续期时间: {friendly}后",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )
            else:
                print("ℹ️ 未找到续期按钮或倒计时，状态未知")
                take_screenshot(page, "no_renew_button")
                send_telegram_message(
                    format_notification(
                        "ℹ️ 无需续期",
                        extra="当前状态未知，请手动检查",
                        expiry_date=current_expiry or "（未获取到）"
                    )
                )

        print("🏁 脚本执行完毕")

    finally:
        try:
            if cm:
                cm.__exit__(None, None, None)
                print("🧹 浏览器已关闭")
        except Exception:
            pass


def _safe_dialog(dialog):
    try:
        dialog.accept()
    except Exception:
        pass


if __name__ == "__main__":
    main()
