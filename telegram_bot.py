import asyncio
import json
import re
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from database import (
    CCD_DIR,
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
    upsert_client_meta,
)
from openvpn_manager import (
    client_exists,
    create_client_sync,
    generate_config,
    get_pki_clients_fast,
    get_server_status,
    speed_monitor,
    unrevoke_client_sync,
)

try:
    from aiogram import Bot, Dispatcher, F, Router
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
) -> Dict[str, Any]:
    now = int(time.time())
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM bot_users WHERE tg_id = ?", (tg_id,)
        ).fetchone()
        if row:
            c_name = client_name if client_name is not None else row["client_name"]
            r_used = ref_used if ref_used is not None else row["ref_used"]
            conn.execute(
                """
                UPDATE bot_users
                SET username = ?, full_name = ?, client_name = ?, ref_used = ?, last_active = ?
                WHERE tg_id = ?
                """,
                (username or row["username"], full_name or row["full_name"], c_name, r_used, now, tg_id),
            )
        else:
            c_name = client_name or ""
            r_used = ref_used or 0
            conn.execute(
                """
                INSERT INTO bot_users (tg_id, username, full_name, client_name, ref_used, created_at, last_active)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (tg_id, username, full_name, c_name, r_used, now, now),
            )
        updated = conn.execute(
            "SELECT * FROM bot_users WHERE tg_id = ?", (tg_id,)
        ).fetchone()
        return dict(updated)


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
            await call.message.answer(welcome, reply_markup=self._main_menu_kb(call.from_user.id))
            await call.answer()

        @router.callback_query(F.data == "menu:why")
        async def cb_why(call: CallbackQuery):
            text = get_setting("bot_text_why_best", DEFAULT_BOT_WHY_BEST)
            await call.message.answer(text, reply_markup=self._back_kb(), disable_web_page_preview=True)
            await call.answer()

        @router.callback_query(F.data == "menu:instr")
        async def cb_instr(call: CallbackQuery):
            user = _get_bot_user(call.from_user.id)
            cname = (user or {}).get("client_name", "")
            url = self._build_share_url(cname) if cname and client_exists(cname) else ""
            text = get_setting("bot_text_instruction", DEFAULT_BOT_INSTRUCTION)
            text = text.replace("{client_name}", cname or "—").replace("{panel_url}", url or "—")
            await call.message.answer(text, reply_markup=self._back_kb(), disable_web_page_preview=True)
            await call.answer()

        @router.callback_query(F.data == "menu:support")
        async def cb_support(call: CallbackQuery):
            text = get_setting("bot_text_support", DEFAULT_BOT_SUPPORT)
            await call.message.answer(text, reply_markup=self._back_kb(), disable_web_page_preview=True)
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
            await call.message.answer(
                "🎁 Введите кодовое слово для получения бесплатного VPN-ключа:",
                reply_markup=self._back_kb(),
            )
            await call.answer()

        @router.callback_query(F.data == "menu:mykey")
        async def cb_mykey(call: CallbackQuery):
            user = _get_bot_user(call.from_user.id)
            cname = (user or {}).get("client_name", "").strip()
            if not cname or not client_exists(cname):
                await call.message.answer(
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

            status_str = "⏸️ На паузе" if is_paused else ("🟢 Онлайн" if is_online else "⚪ Офлайн")
            header = (
                f"📊 Статус: {status_str}\n"
                f"📅 Действует до: {exp_str}\n"
                f"📈 Трафик: {_format_bytes(traffic_bytes)}"
            )
            await call.answer()
            await self._send_key_bundle(call.bot, call.message.chat.id, cname, header=header)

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
            await call.message.answer(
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
            await call.message.answer(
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

        @router.callback_query(F.data == "menu:admin")
        async def cb_admin(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            srv = await asyncio.to_thread(get_server_status)
            pki = await asyncio.to_thread(get_pki_clients_fast)
            valid_cnt = sum(1 for v in pki.values() if v["status"] == "valid")
            online_cnt = len(speed_monitor.online_clients)
            with get_db() as conn:
                u_cnt = conn.execute("SELECT COUNT(*) as c FROM bot_users").fetchone()["c"]
                p_cnt = conn.execute("SELECT COUNT(*) as c FROM bot_payments").fetchone()["c"]

            text = (
                f"👑 Админ-панель\n\n"
                f"🖥️ Сервер OpenVPN: {'🟢 Активен' if srv.get('status') == 'active' else '🔴 Остановлен'}\n"
                f"👥 Онлайн / Всего ключей: {online_cnt} / {valid_cnt}\n"
                f"🤖 Пользователей бота: {u_cnt}\n"
                f"💰 Успешных оплат: {p_cnt}"
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Выдать ключ по имени", callback_data="admin:create")],
                    [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="menu:home")],
                ]
            )
            await call.message.answer(text, reply_markup=kb)
            await call.answer()

        @router.callback_query(F.data == "admin:create")
        async def cb_admin_create(call: CallbackQuery):
            if call.from_user.id not in _parse_admin_ids():
                await call.answer("Нет доступа", show_alert=True)
                return
            self._awaiting_admin_create.add(call.from_user.id)
            await call.message.answer(
                "Введите имя нового клиента (латиница, цифры, _ или -), например: `ivan_phone`\n"
                "Можно добавить срок в днях через пробел: `ivan_phone 30`",
                reply_markup=self._back_kb(),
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

            bot = None
            try:
                bot = Bot(token=token)
                me = await bot.get_me()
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

                self._task = asyncio.create_task(_runner())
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