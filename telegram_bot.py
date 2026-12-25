import asyncio
import json
import re
import shutil
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from database import (
    CCD_DIR,
    DB_PATH,
    DEFAULT_BOT_INSTRUCTION,
    DEFAULT_BOT_SUPPORT,
    DEFAULT_BOT_TARIFFS_JSON,
    DEFAULT_BOT_WELCOME,
    DEFAULT_BOT_WHY_BEST,
    PANEL_PORT,
    get_all_client_meta,
    get_current_domain,
    get_db,
    get_setting,
    set_setting,
    upsert_client_meta,
)
from network_manager import get_system_stats
from openvpn_manager import (
    client_exists,
    create_client_sync,
    domain_tracker,
    generate_config,
    get_pki_clients_fast,
    get_server_status,
    speed_monitor,
    unrevoke_client_sync,
)

import socket

try:
    from aiogram import Bot, Dispatcher, F, Router
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import PRODUCTION, TelegramAPIServer
    from aiogram.filters import Command, CommandObject, CommandStart
    from aiogram.types import (
        BufferedInputFile,
        CallbackQuery,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        LabeledPrice,
        Message,
        PreCheckoutQuery,
    )

    AIOGRAM_AVAILABLE = True
except ImportError:
    AIOGRAM_AVAILABLE = False


def _parse_admin_ids() -> List[int]:
    raw = get_setting("bot_admin_ids", "")
    result: List[int] = []
    for part in re.split(r"[,\s;]+", raw.strip()):
        if part.isdigit():
            result.append(int(part))
    return result


def _get_tariffs() -> List[Dict[str, Any]]:
    raw = get_setting("bot_tariffs_json", DEFAULT_BOT_TARIFFS_JSON)
    try:
        data = json.loads(raw)
        if isinstance(data, list) and data:
            return data
    except Exception:
        pass
    return json.loads(DEFAULT_BOT_TARIFFS_JSON)


def _get_public_base_url() -> str:
    custom = get_setting("bot_public_url", "").strip().rstrip("/")
    if custom:
        if not custom.startswith(("http://", "https://")):
            custom = "https://" + custom
        return custom
    dom = get_current_domain()
    port = get_setting("panel_port", str(PANEL_PORT))
    if port in ("80", "443"):
        scheme = "https" if port == "443" else "http"
        return f"{scheme}://{dom}"
    return f"http://{dom}:{port}"


def _upsert_bot_user(
    tg_id: int,
    username: str = "",
    full_name: str = "",
    client_name: Optional[str] = None,
    ref_used: Optional[int] = None,
    referred_by: Optional[int] = None,
) -> Dict[str, Any]:
    now = int(time.time())
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM bot_users WHERE tg_id = ?", (tg_id,)
        ).fetchone()
        if row:
            c_name = client_name if client_name is not None else row["client_name"]
            r_used = ref_used if ref_used is not None else row["ref_used"]
            cur_ref_by = int(row["referred_by"] or 0) if "referred_by" in row.keys() else 0
            ref_by_val = cur_ref_by
            if referred_by and cur_ref_by == 0 and referred_by != tg_id:
                ref_by_val = int(referred_by)
            conn.execute(
                """
                UPDATE bot_users
                SET username = ?, full_name = ?, client_name = ?, ref_used = ?, referred_by = ?, last_active = ?
                WHERE tg_id = ?
                """,
                (username or row["username"], full_name or row["full_name"], c_name, r_used, ref_by_val, now, tg_id),
            )
        else:
            c_name = client_name or ""
            r_used = ref_used or 0
            ref_by_val = int(referred_by) if (referred_by and referred_by != tg_id) else 0
            conn.execute(
                """
                INSERT INTO bot_users (tg_id, username, full_name, client_name, ref_used, referred_by, created_at, last_active)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tg_id, username, full_name, c_name, r_used, ref_by_val, now, now),
            )
        updated = conn.execute(
            "SELECT * FROM bot_users WHERE tg_id = ?", (tg_id,)
        ).fetchone()
        return dict(updated)


def _format_remaining_time(exp_ts: int) -> str:
    if exp_ts <= 0:
        return "♾️ Бессрочно"
    diff = exp_ts - int(time.time())
    if diff <= 0:
        return "⛔ Истёк"
    days = diff // 86400
    hours = (diff % 86400) // 3600
    if days >= 30:
        months = days // 30
        rem_days = days % 30
        if rem_days > 0:
            return f"{months} мес. {rem_days} дн."
        return f"{months} мес."
    if days > 0:
        return f"{days} дн. {hours} ч."
    return f"{max(1, hours)} ч."


def _has_paid_subscription(tg_id: int) -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as c FROM bot_payments WHERE tg_id = ?", (tg_id,)
        ).fetchone()
        return bool(row and row["c"] > 0)


def _create_backup_archive_sync() -> Tuple[bytes, str]:
    date_str = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    filename = f"openvpn_backup_{date_str}.tar.gz"
    tmp_path = Path(tempfile.gettempdir()) / filename
    env_file = Path(__file__).resolve().parent / ".env"
    with tempfile.TemporaryDirectory() as tmpdir:
        base_dir = Path(tmpdir)
        if Path("/etc/openvpn").exists():
            shutil.copytree(
                "/etc/openvpn",
                base_dir / "openvpn",
                ignore=shutil.ignore_patterns(
                    "*.log", "*.socket", "*.pid", "status*"
                ),
            )
        if Path("/etc/wireguard").exists():
            shutil.copytree(
                "/etc/wireguard", base_dir / "wireguard", dirs_exist_ok=True
            )
        if Path("/etc/dnsmasq.d").exists():
            shutil.copytree(
                "/etc/dnsmasq.d", base_dir / "dnsmasq.d", dirs_exist_ok=True
            )
        if DB_PATH.exists():
            shutil.copy2(DB_PATH, base_dir / "panel.db")
        if env_file.exists():
            shutil.copy2(env_file, base_dir / ".env")

        with tarfile.open(tmp_path, "w:gz") as tar:
            tar.add(base_dir, arcname="backup_data")
    content = tmp_path.read_bytes()
    tmp_path.unlink(missing_ok=True)
    return content, filename


def _get_bot_user(tg_id: int) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM bot_users WHERE tg_id = ?", (tg_id,)
        ).fetchone()
        return dict(row) if row else None


def _record_payment(
    tg_id: int,
    provider: str,
    amount: int,
    currency: str,
    days: int,
    client_name: str,
    payload: str,
) -> None:
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO bot_payments (tg_id, provider, amount, currency, days, client_name, payload, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (tg_id, provider, int(amount), currency, int(days), client_name, payload, int(time.time())),
        )


def _format_bytes(b: int) -> str:
    if not b or b <= 0:
        return "0 B"
    val = float(b)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def _provision_or_extend_client_sync(
    tg_id: int,
    username: str,
    days: int,
    limit_gb: float = 0.0,
    note_prefix: str = "TG",
) -> Tuple[bool, str, str]:
    user = _get_bot_user(tg_id)
    existing_name = (user or {}).get("client_name", "").strip()

    if existing_name and client_exists(existing_name):
        client_name = existing_name
        pki = get_pki_clients_fast()
        if pki.get(client_name, {}).get("status") == "revoked":
            unrevoke_client_sync(client_name)
        meta = get_all_client_meta().get(client_name, {})
        now = int(time.time())
        cur_exp = int(meta.get("expires", 0) or 0)
        if days > 0:
            base = max(now, cur_exp)
            new_exp = base + days * 86400
        else:
            new_exp = 0
        new_limit = int(limit_gb * (1024**3)) if limit_gb > 0 else 0
        upsert_client_meta(
            client_name,
            expires_at=new_exp,
            traffic_limit_bytes=new_limit,
            is_paused=0,
        )
        with get_db() as conn:
            conn.execute("DELETE FROM traffic WHERE client_name = ?", (client_name,))
        speed_monitor.pending_deltas.pop(client_name, None)
        (CCD_DIR / client_name).unlink(missing_ok=True)
        return True, client_name, "extended"

    clean_user = re.sub(r"[^a-zA-Z0-9_-]", "", username or "")[:16]
    base_name = f"tg_{clean_user}_{tg_id}" if clean_user else f"tg_{tg_id}"
    client_name = base_name[:60]
    if client_exists(client_name):
        client_name = f"tg_{tg_id}_{int(time.time()) % 10000}"

    note = f"{note_prefix}: @{username}" if username else f"{note_prefix}: ID {tg_id}"
    ok, msg = create_client_sync(client_name, note=note, limit_gb=limit_gb, ttl_days=days)
    if not ok:
        return False, "", msg
    return True, client_name, "created"


class BotManager:
    def __init__(self) -> None:
        self._bot: Optional[Any] = None
        self._dp: Optional[Any] = None
        self._task: Optional[asyncio.Task] = None
        self._backup_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._running = False
        self._bot_username = ""
        self._last_error = ""
        self._token_encoder: Optional[Callable[[str], str]] = None
        self._awaiting_keyword: set = set()
        self._awaiting_admin_create: set = set()

    def set_token_encoder(self, fn: Callable[[str], str]) -> None:
        self._token_encoder = fn

    def get_status(self) -> Dict[str, Any]:
        return {
            "available": AIOGRAM_AVAILABLE,
            "running": self._running and self._task is not None and not self._task.done(),
            "bot_username": self._bot_username,
            "last_error": self._last_error,
        }

    def _build_share_url(self, client_name: str) -> str:
        if not self._token_encoder:
            return ""
        token = self._token_encoder(client_name)
        return f"{_get_public_base_url()}/d/{token}"

    def _main_menu_kb(self, tg_id: int) -> "InlineKeyboardMarkup":
        rows = []
        stars_on = get_setting("bot_pay_stars_enabled", "1") == "1"
        yk_on = (
            get_setting("bot_pay_yookassa_enabled", "0") == "1"
            and bool(get_setting("bot_yookassa_provider_token", "").strip())
        )
        if stars_on or yk_on:
            rows.append([InlineKeyboardButton(text="🛒 Купить / Продлить VPN", callback_data="menu:buy")])

        user = _get_bot_user(tg_id)
        if get_setting("bot_ref_enabled", "1") == "1" and not (user and user.get("ref_used")):
            rows.append([InlineKeyboardButton(text="🎁 Бесплатный ключ по коду", callback_data="menu:ref")])

        rows.append([InlineKeyboardButton(text="🔑 Мой ключ и статус", callback_data="menu:mykey")])
        if _has_paid_subscription(tg_id):
            rows.append([InlineKeyboardButton(text="🤝 Пригласить друга (+1 мес.)", callback_data="menu:invite")])
        rows.append([
            InlineKeyboardButton(text="🚀 Почему наш VPN?", callback_data="menu:why"),
            InlineKeyboardButton(text="🔐 Инструкция", callback_data="menu:instr"),
        ])
        rows.append([InlineKeyboardButton(text="🆘 Поддержка", callback_data="menu:support")])

        if tg_id in _parse_admin_ids():
            rows.append([InlineKeyboardButton(text="👑 Админ-панель", callback_data="menu:admin")])

        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _back_kb(self) -> "InlineKeyboardMarkup":
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")]]
        )

    async def _edit_or_send(
        self,
        call: "CallbackQuery",
        text: str,
        reply_markup: Optional["InlineKeyboardMarkup"] = None,
    ) -> None:
        try:
            if call.message and call.message.text is not None:
                await call.message.edit_text(
                    text,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                return
        except Exception as e:
            if "message is not modified" in str(e).lower():
                return
        if call.message:
            await call.message.answer(
                text,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )

    async def _send_key_bundle(self, bot: "Bot", chat_id: int, client_name: str, header: str = "") -> None:
        try:
            ovpn_text = await asyncio.to_thread(generate_config, client_name)
        except Exception as e:
            await bot.send_message(chat_id, f"❌ Не удалось сформировать файл конфигурации: {e}")
            return

        share_url = self._build_share_url(client_name)
        caption_parts = []
        if header:
            caption_parts.append(header)
        caption_parts.append(f"🔑 Ваш профиль: {client_name}")
        if share_url:
            caption_parts.append(f"🌐 Ссылка на профиль (QR и быстрый импорт):\n{share_url}")

        ovpn_file = BufferedInputFile(ovpn_text.encode("utf-8"), filename=f"{client_name}.ovpn")
        kb_rows = []
        if share_url and not re.search(r"//(127\.0\.0\.1|localhost)(:|/|$)", share_url):
            kb_rows.append([InlineKeyboardButton(text="🌐 Открыть страницу профиля", url=share_url)])
        kb_rows.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")])

        await bot.send_document(
            chat_id=chat_id,
            document=ovpn_file,
            caption="\n\n".join(caption_parts)[:1024],
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        )

        instr = get_setting("bot_text_instruction", DEFAULT_BOT_INSTRUCTION)
        instr = instr.replace("{client_name}", client_name).replace("{panel_url}", share_url)
        for i in range(0, len(instr), 4000):
            await bot.send_message(chat_id, instr[i : i + 4000], disable_web_page_preview=True)

    async def _notify_admins(self, bot: "Bot", text: str) -> None:
        for admin_id in _parse_admin_ids():
            try:
                await bot.send_message(admin_id, text)
            except Exception:
                pass

    def _build_router(self) -> "Router":
        router = Router()

        @router.message(CommandStart())
        async def cmd_start(message: Message, command: CommandObject):
            tg_user = message.from_user
            if not tg_user:
                return
            self._awaiting_keyword.discard(tg_user.id)
            self._awaiting_admin_create.discard(tg_user.id)

            user_rec = _upsert_bot_user(
                tg_user.id,
                username=tg_user.username or "",
                full_name=tg_user.full_name or "",
            )

            arg = (command.args or "").strip()
            if arg.startswith("ref_"):
                ref_id_str = arg[4:]
                if ref_id_str.isdigit():
                    inviter_id = int(ref_id_str)
                    if inviter_id != tg_user.id and _get_bot_user(inviter_id):
                        _upsert_bot_user(
                            tg_user.id,
                            username=tg_user.username or "",
                            full_name=tg_user.full_name or "",
                            referred_by=inviter_id,
                        )

            ref_on = get_setting("bot_ref_enabled", "1") == "1"
            ref_word = get_setting("bot_ref_keyword", "freevpn").strip()

            if arg and ref_on and ref_word and arg.lower() == ref_word.lower():
                if user_rec.get("ref_used"):
                    await message.answer(
                        "ℹ️ Вы уже получали бесплатный ключ по реферальной ссылке.",
                        reply_markup=self._main_menu_kb(tg_user.id),
                    )
                    return

                ttl_days = int(get_setting("bot_ref_ttl_days", "7") or "0")
                limit_gb = float(get_setting("bot_ref_limit_gb", "0") or "0")
                ok, cname, res_msg = await asyncio.to_thread(
                    _provision_or_extend_client_sync,
                    tg_user.id,
                    tg_user.username or "",
                    ttl_days,
                    limit_gb,
                    "REF",
                )
                if not ok:
                    await message.answer(f"❌ Ошибка выдачи ключа: {res_msg}")
                    return

                _upsert_bot_user(tg_user.id, client_name=cname, ref_used=1)
                period_str = f"{ttl_days} дн." if ttl_days > 0 else "бессрочно"
                await self._send_key_bundle(
                    message.bot,
                    message.chat.id,
                    cname,
                    header=f"🎉 Бесплатный ключ активирован по реферальной ссылке ({period_str})!",
                )
                await self._notify_admins(
                    message.bot,
                    f"🎁 Новый реферальный ключ!\nПользователь: {tg_user.full_name} (@{tg_user.username or '—'}, ID {tg_user.id})\nКлиент: {cname}\nСрок: {period_str}",
                )
                return

            welcome = get_setting("bot_text_welcome", DEFAULT_BOT_WELCOME)
            await message.answer(welcome, reply_markup=self._main_menu_kb(tg_user.id))

        @router.callback_query(F.data == "menu:home")
        async def cb_home(call: CallbackQuery):
            self._awaiting_keyword.discard(call.from_user.id)
            self._awaiting_admin_create.discard(call.from_user.id)
            welcome = get_setting("bot_text_welcome", DEFAULT_BOT_WELCOME)
            await self._edit_or_send(call, welcome, reply_markup=self._main_menu_kb(call.from_user.id))
            await call.answer()

        @router.callback_query(F.data == "menu:why")
        async def cb_why(call: CallbackQuery):
            text = get_setting("bot_text_why_best", DEFAULT_BOT_WHY_BEST)
            await self._edit_or_send(call, text, reply_markup=self._back_kb())
            await call.answer()

        @router.callback_query(F.data == "menu:instr")
        async def cb_instr(call: CallbackQuery):
            user = _get_bot_user(call.from_user.id)
            cname = (user or {}).get("client_name", "")
            url = self._build_share_url(cname) if cname and client_exists(cname) else ""
            text = get_setting("bot_text_instruction", DEFAULT_BOT_INSTRUCTION)
            text = text.replace("{client_name}", cname or "—").replace("{panel_url}", url or "—")
            await self._edit_or_send(call, text[:4096], reply_markup=self._back_kb())
            await call.answer()

        @router.callback_query(F.data == "menu:support")
        async def cb_support(call: CallbackQuery):
            text = get_setting("bot_text_support", DEFAULT_BOT_SUPPORT)
            await self._edit_or_send(call, text, reply_markup=self._back_kb())
            await call.answer()

        @router.callback_query(F.data == "menu:ref")
        async def cb_ref(call: CallbackQuery):
            if get_setting("bot_ref_enabled", "1") != "1":
                await call.answer("Реферальная выдача отключена", show_alert=True)
                return
            user = _get_bot_user(call.from_user.id)
            if user and user.get("ref_used"):
                await call.answer("Вы уже использовали бесплатный ключ", show_alert=True)
                return
            self._awaiting_keyword.add(call.from_user.id)
            await self._edit_or_send(
                call,
                "🎁 Введите кодовое слово для получения бесплатного VPN-ключа:",
                reply_markup=self._back_kb(),
            )
            await call.answer()

        @router.callback_query(F.data == "menu:mykey")
        async def cb_mykey(call: CallbackQuery):
            user = _get_bot_user(call.from_user.id)
            cname = (user or {}).get("client_name", "").strip()
            if not cname or not client_exists(cname):
                await self._edit_or_send(
                    call,
                    "🔑 У вас пока нет активного ключа.\nВы можете купить тариф или получить бесплатный ключ по кодовому слову.",
                    reply_markup=self._main_menu_kb(call.from_user.id),
                )
                await call.answer()
                return

            meta = get_all_client_meta().get(cname, {})
            is_online = cname in speed_monitor.active_sessions
            is_paused = bool(meta.get("is_paused", 0))
            exp_ts = int(meta.get("expires", 0) or 0)
            exp_str = datetime.fromtimestamp(exp_ts).strftime("%d.%m.%Y %H:%M") if exp_ts > 0 else "Без срока"

            traffic_bytes = 0
            with get_db() as conn:
                t_row = conn.execute(
                    "SELECT bytes_recv, bytes_sent FROM traffic WHERE client_name = ?", (cname,)
                ).fetchone()
                if t_row:
                    traffic_bytes = int(t_row["bytes_recv"] or 0) + int(t_row["bytes_sent"] or 0)

            limit_bytes = int(meta.get("limit", 0) or 0)
            rem_time_str = _format_remaining_time(exp_ts)
            if limit_bytes > 0:
                rem_bytes = max(0, limit_bytes - traffic_bytes)
                traffic_line = (
                    f"📈 Трафик: {_format_bytes(traffic_bytes)} / {_format_bytes(limit_bytes)}\n"
                    f"📦 Осталось ГБ: {_format_bytes(rem_bytes)}"
                )
            else:
                traffic_line = (
                    f"📈 Трафик: {_format_bytes(traffic_bytes)}\n"
                    f"📦 Осталось ГБ: ♾️ Безлимит"
                )

            status_str = "⏸️ На паузе" if is_paused else ("🟢 Онлайн" if is_online else "⚪ Офлайн")
            header = (
                f"📊 Статус: {status_str}\n"
                f"📅 Действует до: {exp_str}\n"
                f"⏳ Осталось: {rem_time_str}\n"
                f"{traffic_line}"
            )
            await call.answer()
            await self._send_key_bundle(call.bot, call.message.chat.id, cname, header=header)

        @router.callback_query(F.data == "menu:invite")
        async def cb_invite(call: CallbackQuery):
            if not _has_paid_subscription(call.from_user.id):
                await call.answer(
                    "Реферальная ссылка доступна только после оплаты подписки",
                    show_alert=True,
                )
                return
            user = _get_bot_user(call.from_user.id) or {}
            invites_cnt = int(user.get("ref_invites_count", 0) or 0)
            bot_uname = self._bot_username or "bot"
            ref_link = f"https://t.me/{bot_uname}?start=ref_{call.from_user.id}"
            text = (
                "🤝 Реферальная программа\n\n"
                "Отправьте эту ссылку друзьям. За каждого приглашённого пользователя, "
                "который оплатит подписку, вы автоматически получите +30 дней (1 месяц) бесплатно!\n\n"
                f"🔗 Ваша ссылка:\n{ref_link}\n\n"
                f"👥 Оплативших друзей: {invites_cnt} (получено: +{invites_cnt} мес.)"
            )
            await self._edit_or_send(call, text, reply_markup=self._back_kb())
            await call.answer()

        @router.callback_query(F.data == "menu:buy")
        async def cb_buy(call: CallbackQuery):
            stars_on = get_setting("bot_pay_stars_enabled", "1") == "1"
            yk_on = (
                get_setting("bot_pay_yookassa_enabled", "0") == "1"
                and bool(get_setting("bot_yookassa_provider_token", "").strip())
            )
            if not stars_on and not yk_on:
                await call.answer("Оплата временно отключена", show_alert=True)
                return

            tariffs = _get_tariffs()
            kb_rows = []
            lines = ["🛒 Выберите тариф:\n"]
            for idx, tr in enumerate(tariffs):
                title = tr.get("title", f"{tr.get('days', 30)} дн.")
                days = int(tr.get("days", 30) or 30)
                stars = int(tr.get("stars", 100) or 0)
                rub = int(tr.get("rub", 199) or 0)
                lim = float(tr.get("limit_gb", 0) or 0)
                lim_txt = f" | {lim:g} ГБ" if lim > 0 else " | Безлимит"
                prices = []
                if stars_on and stars > 0:
                    prices.append(f"{stars} ⭐")
                if yk_on and rub > 0:
                    prices.append(f"{rub} ₽")
                price_str = " / ".join(prices) if prices else "—"
                lines.append(f"• {title} ({days} дн.{lim_txt}) — {price_str}")
                kb_rows.append([
                    InlineKeyboardButton(
                        text=f"{title} — {price_str}",
                        callback_data=f"tariff:{idx}",
                    )
                ])
            kb_rows.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")])
            await self._edit_or_send(
                call,
                "\n".join(lines),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
            )
            await call.answer()

        @router.callback_query(F.data.startswith("tariff:"))
        async def cb_tariff_pick(call: CallbackQuery):
            idx_str = call.data.split(":", 1)[1]
            tariffs = _get_tariffs()
            if not idx_str.isdigit() or int(idx_str) >= len(tariffs):
                await call.answer("Тариф не найден", show_alert=True)
                return
            idx = int(idx_str)
            tr = tariffs[idx]
            stars_on = get_setting("bot_pay_stars_enabled", "1") == "1"
            yk_on = (
                get_setting("bot_pay_yookassa_enabled", "0") == "1"
                and bool(get_setting("bot_yookassa_provider_token", "").strip())
            )

            stars = int(tr.get("stars", 0) or 0)
            rub = int(tr.get("rub", 0) or 0)
            title = tr.get("title", "VPN")
            days = int(tr.get("days", 30) or 30)

            kb_rows = []
            if stars_on and stars > 0:
                kb_rows.append([
                    InlineKeyboardButton(
                        text=f"⭐ Оплатить Telegram Stars ({stars} ⭐)",
                        callback_data=f"pay:stars:{idx}",
                    )
                ])
            if yk_on and rub > 0:
                kb_rows.append([
                    InlineKeyboardButton(
                        text=f"💳 Оплатить ЮKassa ({rub} ₽ — только РФ 🇷🇺)",
                        callback_data=f"pay:yookassa:{idx}",
                    )
                ])
            kb_rows.append([InlineKeyboardButton(text="⬅️ Назад к тарифам", callback_data="menu:buy")])

            note = "\n\n⚠️ Оплата через ЮKassa доступна только для карт РФ." if yk_on else ""
            await self._edit_or_send(
                call,
                f"Выбран тариф: {title} ({days} дн.)\nВыберите способ оплаты:{note}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
            )
            await call.answer()

        @router.callback_query(F.data.startswith("pay:"))
        async def cb_pay(call: CallbackQuery):
            parts = call.data.split(":")
            if len(parts) != 3:
                await call.answer("Ошибка", show_alert=True)
                return
            method, idx_str = parts[1], parts[2]
            tariffs = _get_tariffs()
            if not idx_str.isdigit() or int(idx_str) >= len(tariffs):
                await call.answer("Тариф не найден", show_alert=True)
                return
            idx = int(idx_str)
            tr = tariffs[idx]
            title = str(tr.get("title", "VPN"))
            days = int(tr.get("days", 30) or 30)
            limit_gb = float(tr.get("limit_gb", 0) or 0)
            payload = f"vpn:{method}:{idx}:{days}:{limit_gb}"

            await call.answer()
            try:
                if method == "stars":
                    stars = int(tr.get("stars", 0) or 0)
                    await call.bot.send_invoice(
                        chat_id=call.message.chat.id,
                        title=f"VPN — {title}",
                        description=f"Доступ к OpenVPN на {days} дн.",
                        payload=payload,
                        provider_token="",
                        currency="XTR",
                        prices=[LabeledPrice(label=f"VPN {title}", amount=stars)],
                    )
                elif method == "yookassa":
                    rub = int(tr.get("rub", 0) or 0)
                    yk_token = get_setting("bot_yookassa_provider_token", "").strip()
                    if not yk_token:
                        await call.message.answer("❌ Не задан Provider Token ЮKassa в веб-панели.")
                        return
                    await call.bot.send_invoice(
                        chat_id=call.message.chat.id,
                        title=f"VPN — {title}",
                        description=f"Доступ к OpenVPN на {days} дн. (ЮKassa, только РФ)",
                        payload=payload,
                        provider_token=yk_token,
                        currency="RUB",
                        prices=[LabeledPrice(label=f"VPN {title}", amount=rub * 100)],
                    )
            except Exception as e:
                await call.message.answer(f"❌ Не удалось выставить счёт: {e}")

        @router.pre_checkout_query()
        async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
            await pre_checkout_query.answer(ok=True)

        @router.message(F.successful_payment)
        async def on_successful_payment(message: Message):
            sp = message.successful_payment
            tg_user = message.from_user
            if not sp or not tg_user:
                return
            payload = sp.invoice_payload or ""
            parts = payload.split(":")
            method = parts[1] if len(parts) > 1 else "unknown"
            days = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 30
            try:
                limit_gb = float(parts[4]) if len(parts) > 4 else 0.0
            except Exception:
                limit_gb = 0.0

            ok, cname, mode = await asyncio.to_thread(
                _provision_or_extend_client_sync,
                tg_user.id,
                tg_user.username or "",
                days,
                limit_gb,
                "PAY",
            )
            if not ok:
                await message.answer(f"⚠️ Оплата прошла, но возникла ошибка выпуска ключа: {mode}. Напишите в поддержку.")
                return

            _upsert_bot_user(
                tg_user.id,
                username=tg_user.username or "",
                full_name=tg_user.full_name or "",
                client_name=cname,
            )
            amount_human = sp.total_amount if sp.currency == "XTR" else sp.total_amount // 100
            _record_payment(
                tg_user.id,
                method,
                amount_human,
                sp.currency,
                days,
                cname,
                payload,
            )

            action_word = "продлён" if mode == "extended" else "создан"
            period_label = f"на {days} дн." if days > 0 else "(бессрочно)"
            await self._send_key_bundle(
                message.bot,
                message.chat.id,
                cname,
                header=f"✅ Оплата получена! Ваш ключ успешно {action_word} {period_label}.",
            )
            await self._notify_admins(
                message.bot,
                f"💰 Новая оплата ({method.upper()})!\n"
                f"Сумма: {amount_human} {sp.currency}\n"
                f"Пользователь: {tg_user.full_name} (@{tg_user.username or '—'}, ID {tg_user.id})\n"
                f"Клиент: {cname} (+{days} дн.)",
            )

            payer = _get_bot_user(tg_user.id) or {}
            inviter_id = int(payer.get("referred_by", 0) or 0)
            bonus_paid = int(payer.get("ref_bonus_paid", 0) or 0)
            if inviter_id > 0 and inviter_id != tg_user.id and bonus_paid == 0:
                inviter = _get_bot_user(inviter_id)
                if inviter:
                    inv_ok, inv_cname, _ = await asyncio.to_thread(
                        _provision_or_extend_client_sync,
                        inviter_id,
                        inviter.get("username", ""),
                        30,
                        0.0,
                        "REFBONUS",
                    )
                    if inv_ok:
                        with get_db() as conn:
                            conn.execute(
                                "UPDATE bot_users SET ref_bonus_paid = 1 WHERE tg_id = ?",
                                (tg_user.id,),
                            )
                            conn.execute(
                                "UPDATE bot_users SET ref_invites_count = COALESCE(ref_invites_count, 0) + 1 WHERE tg_id = ?",
                                (inviter_id,),
                            )
                        try:
                            await message.bot.send_message(
                                inviter_id,
                                "🎉 Ваш реферал оплатил подписку!\n"
                                f"Вам автоматически начислено +30 дней (1 месяц) бесплатно для ключа {inv_cname}.",
                            )
                        except Exception:
                            pass
                        await self._notify_admins(
                            message.bot,
                            f"🤝 Реферальный бонус начислен!\n"
                            f"Пригласивший ID: {inviter_id} (ключ {inv_cname}, +30 дн.)\n"
                            f"Оплатил реферал: @{tg_user.username or '—'} (ID {tg_user.id})",
                        )

        @router.callback_query(F.data == "menu:admin")
        async def cb_admin(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            srv = await asyncio.to_thread(get_server_status)
            sys_st = await asyncio.to_thread(get_system_stats)
            pki = await asyncio.to_thread(get_pki_clients_fast)
            meta_map = await asyncio.to_thread(get_all_client_meta)

            valid_cnt = sum(1 for v in pki.values() if v["status"] == "valid")
            revoked_cnt = sum(1 for v in pki.values() if v["status"] == "revoked")
            paused_cnt = sum(1 for n, m in meta_map.items() if m.get("is_paused") and n in pki)
            online_cnt = len(speed_monitor.online_clients)

            with get_db() as conn:
                u_cnt = conn.execute("SELECT COUNT(*) as c FROM bot_users").fetchone()["c"]
                p_cnt = conn.execute("SELECT COUNT(*) as c FROM bot_payments").fetchone()["c"]
                tot_row = conn.execute(
                    "SELECT COALESCE(SUM(bytes_recv), 0) as r, COALESCE(SUM(bytes_sent), 0) as s FROM traffic"
                ).fetchone()
                stars_sum = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) as s FROM bot_payments WHERE currency='XTR'"
                ).fetchone()["s"]
                rub_sum = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) as s FROM bot_payments WHERE currency='RUB'"
                ).fetchone()["s"]

            tot_down = int(tot_row["s"] or 0)
            tot_up = int(tot_row["r"] or 0)
            text = (
                f"👑 Админ-панель\n\n"
                f"🖥️ OpenVPN: {'🟢 Активен' if srv.get('status') == 'active' else '🔴 Остановлен'} ({srv.get('domain')}:{srv.get('port')})\n"
                f"💻 CPU: {sys_st.get('cpu', 0)}% | RAM: {sys_st.get('ram_used', 0)}/{sys_st.get('ram_total', 0)} MB\n"
                f"💾 Disk: {sys_st.get('disk_used', 0)}/{sys_st.get('disk_total', 0)} GB | WG Ping: {sys_st.get('wg_ping', '—')}\n\n"
                f"👥 Ключи: 🟢 {online_cnt} онлайн / {valid_cnt} активных\n"
                f"⏸️ На паузе: {paused_cnt} | 🚫 Отозвано: {revoked_cnt}\n"
                f"📊 Трафик: {_format_bytes(tot_down + tot_up)} (↓ {_format_bytes(tot_down)} / ↑ {_format_bytes(tot_up)})\n\n"
                f"🤖 Пользователей бота: {u_cnt}\n"
                f"💰 Оплат: {p_cnt} ({stars_sum} ⭐ / {rub_sum} ₽)"
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="👥 Все ключи и статистика", callback_data="admin:list:0")],
                    [
                        InlineKeyboardButton(text="➕ Выдать ключ", callback_data="admin:create"),
                        InlineKeyboardButton(text="🔄 Обновить", callback_data="menu:admin"),
                    ],
                    [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")],
                ]
            )
            await self._edit_or_send(call, text, reply_markup=kb)
            await call.answer()

        async def _render_admin_clients_page(call: CallbackQuery, page: int) -> None:
            pki = await asyncio.to_thread(get_pki_clients_fast)
            meta_map = await asyncio.to_thread(get_all_client_meta)
            online_set = speed_monitor.online_clients

            def _sort_key(cname: str):
                st = pki[cname]["status"]
                is_paused = bool(meta_map.get(cname, {}).get("is_paused", 0))
                is_on = cname in online_set and not is_paused and st == "valid"
                rank = 0 if is_on else (1 if st == "valid" and not is_paused else (2 if is_paused else 3))
                return (rank, cname.lower())

            all_names = sorted(pki.keys(), key=_sort_key)
            per_page = 12
            total = len(all_names)
            total_pages = max(1, (total + per_page - 1) // per_page)
            page = max(0, min(page, total_pages - 1))
            chunk = all_names[page * per_page : (page + 1) * per_page]

            kb_rows: List[List[InlineKeyboardButton]] = []
            row_buf: List[InlineKeyboardButton] = []
            for cname in chunk:
                st = pki[cname]["status"]
                is_paused = bool(meta_map.get(cname, {}).get("is_paused", 0))
                is_on = cname in online_set and not is_paused and st == "valid"
                icon = "🚫" if st == "revoked" else ("⏸️" if is_paused else ("🟢" if is_on else "⚪"))
                cb = f"ac:{page}:{cname}"
                if len(cb.encode("utf-8")) > 64:
                    cb = f"aci:{page}:{all_names.index(cname)}"
                row_buf.append(InlineKeyboardButton(text=f"{icon} {cname}", callback_data=cb))
                if len(row_buf) == 2:
                    kb_rows.append(row_buf)
                    row_buf = []
            if row_buf:
                kb_rows.append(row_buf)

            nav_row: List[InlineKeyboardButton] = []
            if page > 0:
                nav_row.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"admin:list:{page - 1}"))
            nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data=f"admin:list:{page}"))
            if page + 1 < total_pages:
                nav_row.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"admin:list:{page + 1}"))
            kb_rows.append(nav_row)
            kb_rows.append([
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"admin:list:{page}"),
                InlineKeyboardButton(text="⬅️ Админ-панель", callback_data="menu:admin"),
            ])

            text = (
                f"👥 Все ключи OpenVPN ({total})\n"
                f"🟢 Онлайн: {len(online_set)} | Страница {page + 1} из {total_pages}\n\n"
                f"Нажмите на клиента для просмотра подробной статистики:"
            )
            await self._edit_or_send(call, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))

        async def _render_admin_client_detail(call: CallbackQuery, cname: str, page: int) -> None:
            pki = await asyncio.to_thread(get_pki_clients_fast)
            if cname not in pki:
                await call.answer("Клиент не найден", show_alert=True)
                return

            p_info = pki[cname]
            meta = (await asyncio.to_thread(get_all_client_meta)).get(cname, {})
            is_paused = bool(meta.get("is_paused", 0))
            is_online = cname in speed_monitor.active_sessions and not is_paused and p_info["status"] == "valid"
            sess = speed_monitor.active_sessions.get(cname, {})
            spd = speed_monitor.current_speeds.get(cname, {})

            with get_db() as conn:
                t_row = conn.execute(
                    "SELECT bytes_recv, bytes_sent FROM traffic WHERE client_name = ?", (cname,)
                ).fetchone()
            pend = speed_monitor.pending_deltas.get(cname, [0, 0])
            up_b = (int(t_row["bytes_recv"] or 0) if t_row else 0) + pend[0]
            down_b = (int(t_row["bytes_sent"] or 0) if t_row else 0) + pend[1]

            def _fmt_dt(ts_val: int) -> str:
                return datetime.fromtimestamp(ts_val).strftime("%d.%m.%Y %H:%M") if ts_val > 0 else "—"

            status_str = (
                "🚫 Отозван"
                if p_info["status"] == "revoked"
                else ("⏸️ На паузе" if is_paused else ("🟢 Онлайн" if is_online else "⚪ Офлайн"))
            )
            real_ip = sess.get("real_ip", "—") if is_online else (meta.get("last_real_ip") or "—")
            virt_ip = sess.get("virt_ip", "—") if is_online else (meta.get("last_virt_ip") or "—")
            spd_kbps = int(meta.get("speed_limit_kbps", 0) or 0)
            spd_lim_str = f"{spd_kbps / 8192:.2f} МБ/с" if spd_kbps > 0 else "Без лимита"
            exp_ts = int(meta.get("expires", 0) or 0)
            exp_str = _fmt_dt(exp_ts) if exp_ts > 0 else "Бессрочно"
            lim_b = int(meta.get("limit", 0) or 0)
            lim_str = _format_bytes(lim_b) if lim_b > 0 else "Безлимит"

            lines = [
                f"👤 Клиент: {cname}",
                f"📊 Статус: {status_str}",
            ]
            if meta.get("note"):
                lines.append(f"💬 Заметка: {meta['note']}")
            lines.extend([
                f"🌐 Real IP: {real_ip} | TUN: {virt_ip}",
                f"⚡ Скорость: ↓ {spd.get('down_fmt', '0 B/s') if is_online else '0 B/s'} | ↑ {spd.get('up_fmt', '0 B/s') if is_online else '0 B/s'}",
                f"📈 Трафик: {_format_bytes(down_b + up_b)} (↓ {_format_bytes(down_b)} / ↑ {_format_bytes(up_b)})",
                f"🚧 Лимит трафика: {lim_str} | Скорость: {spd_lim_str}",
                f"📅 Подписка до: {exp_str}",
                f"🔐 Сертификат: {p_info.get('created', '—')} → {p_info.get('expires', '—')}",
                f"🕒 Вход: {_fmt_dt(int(meta.get('last_connected_at', 0) or 0))}",
                f"🕒 Выход: {_fmt_dt(int(meta.get('last_disconnected_at', 0) or 0))}",
            ])

            top_doms = await asyncio.to_thread(domain_tracker.get_client_top_domains, cname, 5)
            if top_doms:
                lines.append("\n🌐 Топ-5 доменов:")
                for item in top_doms:
                    lines.append(f"• {item['domain']} (×{item['count']})")

            kb_rows: List[List[InlineKeyboardButton]] = []
            if p_info["status"] == "valid" and len(f"as:{page}:{cname}".encode("utf-8")) <= 64:
                kb_rows.append([
                    InlineKeyboardButton(text="🔑 Отправить ключ", callback_data=f"as:{page}:{cname}"),
                    InlineKeyboardButton(
                        text="▶️ Снять паузу" if is_paused else "⏸️ На паузу",
                        callback_data=f"ap:{page}:{cname}",
                    ),
                ])
            kb_rows.append([
                InlineKeyboardButton(text="🔄 Обновить", callback_data=f"ac:{page}:{cname}" if len(f"ac:{page}:{cname}".encode("utf-8")) <= 64 else f"admin:list:{page}"),
                InlineKeyboardButton(text="⬅️ К списку", callback_data=f"admin:list:{page}"),
            ])
            await self._edit_or_send(call, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))

        @router.callback_query(F.data.startswith("admin:list:"))
        async def cb_admin_list(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            p_str = call.data.split(":")[2]
            page = int(p_str) if p_str.isdigit() else 0
            await _render_admin_clients_page(call, page)
            await call.answer()

        @router.callback_query(F.data.startswith("ac:"))
        async def cb_admin_client(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            _, p_str, cname = call.data.split(":", 2)
            page = int(p_str) if p_str.isdigit() else 0
            await _render_admin_client_detail(call, cname, page)
            await call.answer()

        @router.callback_query(F.data.startswith("aci:"))
        async def cb_admin_client_by_idx(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            _, p_str, idx_str = call.data.split(":", 2)
            page = int(p_str) if p_str.isdigit() else 0
            pki = await asyncio.to_thread(get_pki_clients_fast)
            names = sorted(pki.keys(), key=lambda x: x.lower())
            if not idx_str.isdigit() or int(idx_str) >= len(names):
                await call.answer("Клиент не найден", show_alert=True)
                return
            await _render_admin_client_detail(call, names[int(idx_str)], page)
            await call.answer()

        @router.callback_query(F.data.startswith("as:"))
        async def cb_admin_send_key(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            _, _, cname = call.data.split(":", 2)
            await call.answer("Отправляю ключ...")
            await self._send_key_bundle(call.bot, call.message.chat.id, cname, header=f"🔑 Ключ клиента {cname}:")

        @router.callback_query(F.data.startswith("ap:"))
        async def cb_admin_toggle_pause(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            _, p_str, cname = call.data.split(":", 2)
            page = int(p_str) if p_str.isdigit() else 0
            meta = (await asyncio.to_thread(get_all_client_meta)).get(cname, {})
            new_paused = 0 if meta.get("is_paused", 0) == 1 else 1
            await asyncio.to_thread(upsert_client_meta, cname, is_paused=new_paused)
            ccd_path = CCD_DIR / cname
            CCD_DIR.mkdir(parents=True, exist_ok=True)
            if new_paused == 1:
                ccd_path.write_text("disable\n", encoding="utf-8")
                await speed_monitor.kick_client(cname)
            else:
                ccd_path.unlink(missing_ok=True)
            await call.answer("⏸️ Поставлен на паузу" if new_paused else "▶️ Снят с паузы")
            await _render_admin_client_detail(call, cname, page)

        @router.callback_query(F.data == "admin:create")
        async def cb_admin_create(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            self._awaiting_admin_create.add(call.from_user.id)
            await self._edit_or_send(
                call,
                "Введите имя нового клиента (латиница, цифры, _ или -), например: ivan_phone\n"
                "Можно добавить срок в днях через пробел: ivan_phone 30",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text="⬅️ Админ-панель", callback_data="menu:admin")]]
                ),
            )
            await call.answer()

        @router.message(F.text)
        async def on_text(message: Message):
            tg_user = message.from_user
            if not tg_user or not message.text:
                return
            txt = message.text.strip()

            if tg_user.id in self._awaiting_admin_create and tg_user.id in _parse_admin_ids():
                self._awaiting_admin_create.discard(tg_user.id)
                parts = txt.split()
                cname = parts[0]
                days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
                ok, msg = await asyncio.to_thread(create_client_sync, cname, "Created via Bot Admin", 0.0, days)
                if not ok:
                    await message.answer(f"❌ Ошибка: {msg}", reply_markup=self._main_menu_kb(tg_user.id))
                    return
                await self._send_key_bundle(
                    message.bot,
                    message.chat.id,
                    cname,
                    header=f"✅ Клиент {cname} создан администратором!",
                )
                return

            if tg_user.id in self._awaiting_keyword:
                self._awaiting_keyword.discard(tg_user.id)
                ref_word = get_setting("bot_ref_keyword", "freevpn").strip()
                if not ref_word or txt.lower() != ref_word.lower():
                    await message.answer(
                        "❌ Неверное кодовое слово. Попробуйте ещё раз.",
                        reply_markup=self._main_menu_kb(tg_user.id),
                    )
                    return

                user_rec = _upsert_bot_user(
                    tg_user.id,
                    username=tg_user.username or "",
                    full_name=tg_user.full_name or "",
                )
                if user_rec.get("ref_used"):
                    await message.answer(
                        "ℹ️ Вы уже получали бесплатный ключ.",
                        reply_markup=self._main_menu_kb(tg_user.id),
                    )
                    return

                ttl_days = int(get_setting("bot_ref_ttl_days", "7") or "0")
                limit_gb = float(get_setting("bot_ref_limit_gb", "0") or "0")
                ok, cname, res_msg = await asyncio.to_thread(
                    _provision_or_extend_client_sync,
                    tg_user.id,
                    tg_user.username or "",
                    ttl_days,
                    limit_gb,
                    "REF",
                )
                if not ok:
                    await message.answer(f"❌ Ошибка выдачи ключа: {res_msg}")
                    return

                _upsert_bot_user(tg_user.id, client_name=cname, ref_used=1)
                period_str = f"{ttl_days} дн." if ttl_days > 0 else "бессрочно"
                await self._send_key_bundle(
                    message.bot,
                    message.chat.id,
                    cname,
                    header=f"🎉 Кодовое слово принято! Ваш бесплатный ключ ({period_str}):",
                )
                await self._notify_admins(
                    message.bot,
                    f"🎁 Выдан ключ по кодовому слову!\nПользователь: {tg_user.full_name} (@{tg_user.username or '—'}, ID {tg_user.id})\nКлиент: {cname}",
                )
                return

            await message.answer(
                "Выберите действие в меню 👇",
                reply_markup=self._main_menu_kb(tg_user.id),
            )

        return router

    async def start(self) -> Tuple[bool, str]:
        async with self._lock:
            if not AIOGRAM_AVAILABLE:
                self._last_error = "Не установлен пакет aiogram (pip install aiogram>=3.10.0)"
                self._running = False
                return False, self._last_error

            token = get_setting("bot_token", "").strip()
            if not token:
                self._last_error = "Не указан токен бота"
                self._running = False
                return False, self._last_error

            await self._stop_unlocked()

            proxy_url = get_setting("bot_proxy_url", "").strip()
            api_url = get_setting("bot_api_url", "").strip().rstrip("/")
            api_server = TelegramAPIServer.from_base(api_url) if api_url else PRODUCTION

            bot = None
            try:
                session = AiohttpSession(
                    proxy=proxy_url or None,
                    api=api_server,
                    timeout=15,
                )
                session._connector_init["family"] = socket.AF_INET
                bot = Bot(token=token, session=session)
                me = await asyncio.wait_for(bot.get_me(), timeout=10.0)
                dp = Dispatcher()
                dp.include_router(self._build_router())

                self._bot = bot
                self._dp = dp
                self._bot_username = me.username or ""
                self._last_error = ""
                self._running = True

                async def _runner():
                    try:
                        await dp.start_polling(bot, handle_signals=False)
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        self._last_error = str(exc)
                    finally:
                        self._running = False

                async def _daily_backup_loop():
                    while self._running:
                        try:
                            if get_setting("bot_daily_backup_enabled", "0") == "1":
                                now_dt = datetime.now()
                                today_str = now_dt.strftime("%Y-%m-%d")
                                if (
                                    now_dt.hour == 0
                                    and now_dt.minute == 0
                                    and get_setting("bot_daily_backup_last_date", "") != today_str
                                ):
                                    content, filename = await asyncio.to_thread(
                                        _create_backup_archive_sync
                                    )
                                    for admin_id in _parse_admin_ids():
                                        try:
                                            b_file = BufferedInputFile(content, filename=filename)
                                            await bot.send_document(
                                                chat_id=admin_id,
                                                document=b_file,
                                                caption=f"📦 Автоматическая резервная копия ({today_str} 00:00)",
                                            )
                                        except Exception:
                                            pass
                                    await asyncio.to_thread(
                                        set_setting, "bot_daily_backup_last_date", today_str
                                    )
                        except asyncio.CancelledError:
                            break
                        except Exception:
                            pass
                        await asyncio.sleep(30)

                self._task = asyncio.create_task(_runner())
                self._backup_task = asyncio.create_task(_daily_backup_loop())
                return True, f"Бот @{self._bot_username} запущен"
            except Exception as e:
                self._last_error = str(e)
                self._running = False
                for b in (bot, self._bot):
                    if b:
                        try:
                            await b.session.close()
                        except Exception:
                            pass
                self._bot = None
                self._dp = None
                return False, self._last_error

    async def _stop_unlocked(self) -> None:
        self._running = False
        if self._dp:
            try:
                await self._dp.stop_polling()
            except Exception:
                pass
        if self._backup_task and not self._backup_task.done():
            self._backup_task.cancel()
            try:
                await self._backup_task
            except Exception:
                pass
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except Exception:
                pass
        if self._bot:
            try:
                await self._bot.session.close()
            except Exception:
                pass
        self._backup_task = None
        self._task = None
        self._dp = None
        self._bot = None

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()

    async def restart(self) -> Tuple[bool, str]:
        await self.stop()
        return await self.start()

    async def sync_with_settings(self) -> Tuple[bool, str]:
        if get_setting("bot_enabled", "0") == "1":
            return await self.restart()
        await self.stop()
        return True, "Бот остановлен"


bot_manager = BotManager()