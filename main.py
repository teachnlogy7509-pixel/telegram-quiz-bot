import asyncio
import io
import json
import logging
import re
import sys
import random
import os
import tempfile
import shutil
import traceback
import yt_dlp
import httpx
from urllib.parse import quote_plus
from datetime import datetime, timedelta

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (Application, CommandHandler, ContextTypes,
                         MessageHandler, PollAnswerHandler, filters, ConversationHandler,
                         CallbackQueryHandler, TypeHandler, ApplicationHandlerStop)

import config
import database as db
import leaderboard
import quiz as quiz_module
import vip_question_engine
import persistent_scores
import app_update_notifier
import vip_commands
import vip_scheduler
import rathod_ai
import multi_provider
import premium_hub
import scheduler as sched_module
import supabase_sync
import study_notes
import neet_hindi
from quiz import verify_gemini_key, verify_groq_keys, generate_voice_response, generate_questions_from_pdf

# Logging
logging.basicConfig(
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    level=logging.INFO,
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

# Admin Settings — Railway variable supports one or more comma/space-separated IDs.
def _load_admin_ids() -> list[int]:
    raw = os.getenv("ADMIN_IDS", "")
    ids = {
        int(value)
        for value in re.findall(r"\d+", raw)
        if value and int(value) > 0
    }
    # Backward-compatible owner fallback when Railway variable is absent.
    if not ids:
        ids.add(8043570403)
    return sorted(ids)


ADMIN_IDS = _load_admin_ids()
logger.info("Loaded %s admin ID(s): %s", len(ADMIN_IDS), ADMIN_IDS)

OWNER_INTRO = """
👑 *RATHOD HUB के Founder & Owner*

नाम: *Ashish Rathod*
स्थान: *Morena, Madhya Pradesh*
भूमिका: *NEET Student, Founder और Education-Tech Creator*

Ashish Rathod ने RATHOD HUB को NEET aspirants—खासकर Hindi-medium students—की पढ़ाई को आसान, interactive और technology-powered बनाने के उद्देश्य से शुरू किया है।

उनके vision के अंतर्गत:
• RATHOD HUB App
• Telegram Quiz Bot
• Hindi NEET-level quizzes
• AI-powered study tools
• Leaderboard, schedules और study resources
• RATHOD SAKHI AI companion

तैयार और विकसित किए जा रहे हैं। उनका लक्ष्य students को एक ही ecosystem में practice, guidance, motivation और useful study technology उपलब्ध कराना है। 📚🚀

_“Technology का सही उपयोग हर student तक बेहतर education पहुँचा सकता है।”_
""".strip()


async def cmd_owner_intro(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type not in ("group", "supergroup"):
        return
    await update.effective_message.reply_text(
        OWNER_INTRO, parse_mode=ParseMode.MARKDOWN
    )


async def observe_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Remember every group where the bot receives an update for broadcasts."""
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        try:
            db.remember_group(chat.id, chat.title or "")
        except Exception:
            logger.exception("Could not remember group")


async def private_support_relay(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Private chat is only an admin support relay plus /link."""
    chat = update.effective_chat
    if not chat or chat.type != "private":
        return
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        raise ApplicationHandlerStop

    text = (message.text or "").strip() if message else ""
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""

    user_id = user.id
    if command == "/link":
        return
    if command == "/broadcast" and user_id in ADMIN_IDS:
        return

    # The admin replies directly to the user's forwarded/copied support message.
    if user_id in ADMIN_IDS:
        replied = message.reply_to_message
        route = db.get_support_route(user_id, replied.message_id) if replied else None
        if route:
            try:
                await context.bot.copy_message(
                    chat_id=int(route["user_id"]),
                    from_chat_id=chat.id,
                    message_id=message.message_id,
                )
                await message.reply_text(
                    f"✅ Reply {route.get('user_name') or 'user'} को भेज दिया।"
                )
            except Exception as exc:
                logger.exception("Admin support reply failed")
                await message.reply_text(f"❌ Reply नहीं भेजा गया: {str(exc)[:180]}")
            raise ApplicationHandlerStop
        if command == "/start":
            await message.reply_text(
                "🛠 Admin Support Inbox\n\n"
                "किसी forwarded user message पर Reply करें—आपका reply उसी user को "
                "private chat में पहुँच जाएगा।\n\n"
                "/broadcast भी यहाँ काम करेगा।"
            )
        raise ApplicationHandlerStop

    if command == "/start":
        await message.reply_text(
            "🙏 नमस्ते! यह bot का private Help Desk है।\n\n"
            "अपना सवाल या message सीधे यहाँ भेजिए। वह privately admin तक पहुँच जाएगा। "
            "Admin का reply भी इसी chat में आएगा।\n\n"
            "🔗 Rathod Hub account जोड़ने के लिए: /link CODE\n\n"
            "Quiz और बाकी commands केवल group में काम करते हैं।"
        )
        raise ApplicationHandlerStop

    # Every other private message is delivered separately to every configured admin.
    delivered_count = 0
    for admin_id in ADMIN_IDS:
        try:
            try:
                delivered = await context.bot.forward_message(
                    chat_id=admin_id,
                    from_chat_id=chat.id,
                    message_id=message.message_id,
                )
            except Exception:
                delivered = await context.bot.copy_message(
                    chat_id=admin_id,
                    from_chat_id=chat.id,
                    message_id=message.message_id,
                )
            db.save_support_route(
                admin_id, delivered.message_id, user.id, user.full_name
            )
            delivered_count += 1
        except Exception:
            logger.exception("Private support forwarding failed for admin %s", admin_id)

    if delivered_count:
        await message.reply_text(
            "✅ आपका message admin team को भेज दिया गया है। "
            "Reply आने पर यहीं दिखाई देगा।"
        )
    else:
        await message.reply_text(
            "❌ अभी message admin team तक नहीं पहुँच पाया। बाद में फिर कोशिश करें।"
        )
    raise ApplicationHandlerStop


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner-only broadcast to every group previously seen by the bot."""
    if not update.effective_user or update.effective_user.id not in ADMIN_IDS:
        return
    message = update.effective_message
    replied = message.reply_to_message if message else None
    text = " ".join(context.args or []).strip()
    if not replied and not text:
        return await message.reply_text(
            "इस्तेमाल: /broadcast <message>\n"
            "या किसी message/photo पर reply करके /broadcast भेजें।"
        )
    groups = db.get_known_groups()
    if not groups:
        return await message.reply_text(
            "अभी कोई known group नहीं है। Bot को group में एक update मिलने दीजिए।"
        )
    sent = failed = 0
    status = await message.reply_text(f"📣 Broadcast शुरू—{len(groups)} groups…")
    for row in groups:
        try:
            if replied:
                await context.bot.copy_message(
                    chat_id=int(row["chat_id"]),
                    from_chat_id=update.effective_chat.id,
                    message_id=replied.message_id,
                )
            else:
                await context.bot.send_message(int(row["chat_id"]), text)
            sent += 1
        except Exception:
            failed += 1
            logger.warning("Broadcast failed for chat %s", row["chat_id"])
        await asyncio.sleep(0.06)
    await status.edit_text(f"✅ Broadcast complete\nSent: {sent}\nFailed: {failed}")


async def announce_left_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    member = message.left_chat_member if message else None
    if not member or member.is_bot:
        return
    actor = message.from_user
    if actor and actor.id != member.id:
        text = f"👋 {member.full_name} को group से हटा दिया गया।"
    else:
        text = f"👋 {member.full_name} ने group छोड़ दिया।"
    await message.reply_text(text)

# Upgrade every /quiz, /pyq, scheduled and PDF quiz with persistent anti-repeat memory.
multi_provider.install(quiz_module)
vip_question_engine.install(quiz_module)
# Supabase is the score source of truth; SQLite remains an offline fallback.
persistent_scores.install(db, leaderboard, quiz_module)
vip_commands.install(quiz_module)

# ADMIN CONTROL MIDDLEWARE
async def check_bot_active(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if chat is None or user is None:
        return True

    chat_id = chat.id
    user_id = user.id

    # Admin can always use /on even when the chat is paused.
    if update.message and update.message.text:
        text = update.message.text.strip()
        if text.startswith('/on') and user_id in ADMIN_IDS:
            return True

    active = db.is_bot_active(chat_id)
    if active:
        return True

    # Never silently drop commands: explain why the bot did not respond.
    if update.message:
        try:
            await update.message.reply_text(
                "⏸️ Bot अभी इस chat में PAUSED है। Admin `/on` भेजकर इसे चालू कर सकता है।",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            logger.exception("Failed to send bot-paused notice")
    return False



async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the exact Telegram chat ID needed for Railway update announcements."""
    if not await check_bot_active(update, context):
        return
    await update.message.reply_text(f"🆔 Chat ID: `{update.effective_chat.id}`", parse_mode=ParseMode.MARKDOWN)




async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context):
        return
    await update.message.reply_text(f"🆔 Chat ID: `{update.effective_chat.id}`", parse_mode=ParseMode.MARKDOWN)


async def cmd_testupdate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    try:
        sent = await app_update_notifier.check_once(context.bot, force=True, test=True)
        await update.message.reply_text("✅ Test update notification group में भेज दिया।" if sent else "❌ APP_UPDATE_CHAT_ID missing/invalid या GitHub APK नहीं मिला।")
    except Exception as exc:
        await update.message.reply_text(f"❌ Test notification failed: {str(exc)[:250]}")


async def cmd_qtypes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context):
        return
    await update.message.reply_text(
        "👑 *RATHOD VIP Question Engine*\n\n"
        "✅ NCERT fact & conceptual\n"
        "✅ Statement I/II & Assertion–Reason\n"
        "✅ Correct/incorrect combinations\n"
        "✅ Match, sequence, case & application\n"
        "✅ Numerical/data/PYQ-inspired traps\n"
        "✅ Persistent exact + near-duplicate blocking\n\n"
        "Use `/quiz <topic> <number>` or `/pyq <topic> <number>`.",
        parse_mode=ParseMode.MARKDOWN,
    )

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    logger.error("UNHANDLED TELEGRAM UPDATE ERROR: %s", err)
    if err:
        logger.error("TRACEBACK:\n%s", "".join(traceback.format_exception(type(err), err, err.__traceback__)))
    else:
        logger.error("No exception object was provided by python-telegram-bot.")
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "❌ Bot में error आया। Railway logs में `UNHANDLED TELEGRAM UPDATE ERROR` देखें।"
            )
    except Exception:
        logger.exception("Failed to send error message to user")

async def cmd_bot_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    chat_id = update.effective_chat.id
    db.set_bot_status(chat_id, True)
    await update.message.reply_text("🟢 *Bot is now ACTIVE!* अब बोट सभी मैसेज और कमांड का जवाब देगा।", parse_mode=ParseMode.MARKDOWN)

async def cmd_bot_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    chat_id = update.effective_chat.id
    db.set_bot_status(chat_id, False)
    await update.message.reply_text("🔴 *Bot is now PAUSED!* अब बोट किसी भी मैसेज या कमांड का जवाब नहीं देगा।", parse_mode=ParseMode.MARKDOWN)

async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Link a Telegram user to the Rathod Hub app account.

    Flow:
    1) In the app, user generates code.
    2) User sends: /link CODE
    3) Bot confirms linking via Supabase RPC (service_role).
    """
    if not await check_bot_active(update, context):
        return
    if not update.message:
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("🔐 `/link CODE` केवल bot के private chat में भेजें।", parse_mode=ParseMode.MARKDOWN)
        return

    args = context.args or []
    if len(args) != 1:
        await update.message.reply_text("Usage: /link CODE\nExample: /link A1B2C3")
        return

    code = (args[0] or "").strip().upper()
    user = update.effective_user
    if not user:
        await update.message.reply_text("User not found.")
        return

    try:
        res = supabase_sync.confirm_link(
            code=code,
            telegram_user_id=int(user.id),
            username=user.username or "",
            name=user.full_name or (user.first_name or "Telegram User"),
        )
    except Exception as exc:
        logger.exception("/link failed")
        await update.message.reply_text(f"❌ Link failed: {str(exc)[:200]}")
        return

    if res.get("success"):
        await update.message.reply_text("✅ Linked successfully! Ab app me Telegram Score open karke leaderboard dekho.")
    else:
        await update.message.reply_text(f"❌ Link failed: {res.get('error','Unknown error')}")

# PDF FILE MANAGER
WAITING_FOR_FILE, WAITING_FOR_NAME = range(2)

async def addfile_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("⛔️ केवल Admin ही फाइल्स अपलोड कर सकते हैं।")
        return ConversationHandler.END
    await update.message.reply_text("📂 कृपया PDF या Document फाइल भेजें। (रद्द करने के लिए /cancel टाइप करें)")
    return WAITING_FOR_FILE

async def addfile_receive_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.document:
        await update.message.reply_text("⚠️ कृपया एक मान्य फाइल/Document भेजें।")
        return WAITING_FOR_FILE
    context.user_data['temp_file_id'] = update.message.document.file_id
    await update.message.reply_text("✅ फाइल प्राप्त हुई! अब इस फाइल का नाम टाइप करके भेजें।")
    return WAITING_FOR_NAME

async def addfile_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    file_name = update.message.text.strip()
    file_id = context.user_data.get('temp_file_id')
    uploader_id = update.effective_user.id
    if db.save_pdf(file_name, file_id, uploader_id):
        await update.message.reply_text(f"🎉 फाइल सफलतापूर्व�� '{file_name}' नाम से सेव हो गई!")
    else:
        await update.message.reply_text(f"⚠️ '{file_name}' नाम से फाइल पहले ही मौजूद है।")
    context.user_data.clear()
    return ConversationHandler.END

async def addfile_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("🚫 फाइल अपलोड रद्द कर दिया गया है।")
    return ConversationHandler.END

async def cmd_pdfquiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Generate MCQs from a saved PDF: /pdfquiz <file name> <number>."""
    if not await check_bot_active(update, context):
        return

    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "📄 इस्तेमाल: /pdfquiz <PDF का नाम> <प्रश्नों की संख्या>\n"
            "उदाहरण: /pdfquiz Biology Chapter 1 10"
        )
        return

    try:
        count = int(args[-1])
    except ValueError:
        await update.message.reply_text("❗ आखिरी में प्रश्नों की संख्या दें, जैसे: /pdfquiz Biology 10")
        return

    if not 1 <= count <= 50:
        await update.message.reply_text("❗ प्रश्नों की संख्या 1 से 50 के बीच रखें।")
        return

    file_name = " ".join(args[:-1]).strip()
    file_id = db.get_pdf(file_name)
    if not file_id:
        await update.message.reply_text(
            f"❌ '{file_name}' नाम की PDF नहीं मिली। पहले /files से नाम देखें।"
        )
        return

    wait_msg = await update.message.reply_text(
        f"📄 *{file_name}* से {count} प्रश्न बनाए जा रहे हैं…\n"
        "⏳ PDF को Gemini पढ़ रहा है।",
        parse_mode=ParseMode.MARKDOWN,
    )

    temp_path = None
    try:
        tg_file = await context.bot.get_file(file_id)
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            temp_path = tmp.name
        await tg_file.download_to_drive(temp_path)

        with open(temp_path, "rb") as fh:
            pdf_bytes = fh.read()

        if len(pdf_bytes) > 20 * 1024 * 1024:
            raise RuntimeError("PDF बहुत बड़ी है। कृपया 20 MB से छोटी PDF इस्तेमाल करें।")

        questions = await generate_questions_from_pdf(pdf_bytes, file_name, count)

        try:
            await wait_msg.delete()
        except Exception:
            pass

        chat_id = update.effective_chat.id
        user = update.effective_user
        timer = db.get_group_timer(chat_id)

        if chat_id < 0:
            session = quiz_module.start_group_session(
                chat_id, questions, f"PDF: {file_name}", timer
            )
            await update.message.reply_text(
                f"📄 *PDF Quiz शुरू!*\n\n📚 {file_name}\n❓ Questions: {len(questions)}",
                parse_mode=ParseMode.MARKDOWN,
            )
            await quiz_module.send_group_question(context.bot, session)
            task = asyncio.create_task(
                quiz_module._advance_group_after_timeout(context.bot, chat_id, 0)
            )
            session["advance_job"] = task
        else:
            db.ensure_user(user.id, chat_id, user.username, user.full_name)
            session = quiz_module.start_session(
                user.id, chat_id, questions, f"PDF: {file_name}", "quiz", timer
            )
            await update.message.reply_text(
                f"📄 *PDF Quiz शुरू!*\n\n📚 {file_name}\n❓ Questions: {len(questions)}",
                parse_mode=ParseMode.MARKDOWN,
            )
            await quiz_module.send_question(context.bot, session)
            task = asyncio.create_task(
                quiz_module._advance_after_timeout(context.bot, user.id, 0)
            )
            session["advance_job"] = task

    except Exception as exc:
        logger.exception("PDF quiz failed")
        await wait_msg.edit_text(
            "❌ PDF से questions नहीं बन पाए।\n\n"
            f"कारण: {str(exc)[:300]}"
        )
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


async def send_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    if not context.args:
        await update.message.reply_text("⚠️ सही तरीका: /file <नाम>")
        return
    file_name = " ".join(context.args)
    file_id = db.get_pdf(file_name)
    if file_id:
        await update.message.reply_text(f"📤 '{file_name}' भेजी जा रही है...")
        await context.bot.send_document(chat_id=update.effective_chat.id, document=file_id)
    else:
        await update.message.reply_text("❌ यह फाइल नहीं मिली। लिस्ट देखने के लिए /files का उपयोग करें।")

async def list_files(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    files = db.list_pdfs()
    if not files:
        await update.message.reply_text("📭 अभी तक कोई फाइल उपलब्ध नहीं है।")
        return
    text = "📚 Available Files:\n\n"
    for f in files:
        text += f"▪️ `{f}`\n"
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)

FALLBACK_IMAGE_MODELS = {
    "zimage": ("zimage", "Z-Image Turbo"),
    "mai": ("microsoft/mai-image-2.5-flash", "MAI Image Flash"),
    "dreamshaper": ("dreamshaper", "DreamShaper"),
}
_IMAGE_CATALOG_CACHE = {"expires": 0.0, "models": None}


def _pollinations_headers():
    key = getattr(config, "POLLINATIONS_API_KEY", "").strip()
    return {"Authorization": "Bearer " + key} if key else {}


def _model_alias(model):
    aliases = [str(x).strip().lower() for x in model.get("aliases") or [] if str(x).strip()]
    preferred = [x for x in aliases if "/" not in x and len(x) <= 28]
    if preferred:
        return preferred[0]
    return str(model.get("name") or "model").rsplit("/", 1)[-1].lower()


async def _live_non_paid_image_models(force=False):
    """Return current non-paid image models; cache for 15 minutes."""
    now = asyncio.get_running_loop().time()
    cached = _IMAGE_CATALOG_CACHE.get("models")
    if cached and not force and now < _IMAGE_CATALOG_CACHE.get("expires", 0):
        return cached
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        response = await client.get(
            "https://gen.pollinations.ai/image/models",
            headers=_pollinations_headers(),
        )
        response.raise_for_status()
        payload = response.json()
    models = []
    for item in payload if isinstance(payload, list) else []:
        if item.get("category") != "image":
            continue
        if item.get("paid_only") is True:
            continue
        if "image" not in (item.get("output_modalities") or []):
            continue
        if (item.get("health") or {}).get("status") == "down":
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        models.append({
            "name": name,
            "alias": _model_alias(item),
            "title": str(item.get("title") or name).strip(),
            "community": bool(item.get("community")),
            "status": str((item.get("health") or {}).get("status") or "unknown"),
            "aliases": [str(x).strip().lower() for x in item.get("aliases") or []],
        })
    if not models:
        raise RuntimeError("No live non-paid image models were returned")
    _IMAGE_CATALOG_CACHE.update(expires=now + 900, models=models)
    return models


def _fallback_catalog():
    return [
        {"name": model, "alias": alias, "title": title, "community": False,
         "status": "fallback", "aliases": [alias]}
        for alias, (model, title) in FALLBACK_IMAGE_MODELS.items()
    ]


def _catalog_lookup(models):
    lookup = {}
    for item in models:
        keys = [item["alias"], item["name"].lower(), *item.get("aliases", [])]
        for key in keys:
            if key and key not in lookup:
                lookup[key] = item
    return lookup


def _pollinations_image_url(prompt, model):
    seed = random.randint(1, 2_147_483_647)
    return (
        "https://gen.pollinations.ai/image/" + quote_plus(prompt)
        + f"?model={quote_plus(model)}&width=1024&height=1024&seed={seed}&safe=true"
    )


async def cmd_imagemodels(update, context):
    if not await check_bot_active(update, context):
        return
    try:
        models = await _live_non_paid_image_models(force=True)
        source = "Live non-paid catalogue"
    except Exception as exc:
        logger.warning("Live image catalogue failed: %s", exc)
        models = _fallback_catalog()
        source = "Fallback catalogue"
    lines = [f"🎨 {source} ({len(models)} models)", ""]
    for item in models:
        badge = " • community" if item["community"] else ""
        lines.append(f"• {item['alias']} — {item['title']}{badge}")
        if sum(len(x) + 1 for x in lines) > 3500:
            lines.append("…बाकी models live catalogue में उपलब्ध हैं।")
            break
    lines.extend(["", "Use: /image <topic>", "Or: /image <model-alias> <topic>"])
    await update.message.reply_text("\n".join(lines))


async def cmd_image(update, context):
    """Create an educational illustration using current non-paid models."""
    if not await check_bot_active(update, context):
        return
    args = list(context.args or [])
    if not args:
        await update.message.reply_text(
            "इस्तेमाल: /image <topic>\n"
            "उदाहरण: /image fungi\n"
            "Models: /imagemodels\n"
            "Readable notes: /studynote fungi"
        )
        return
    try:
        models = await _live_non_paid_image_models()
    except Exception as exc:
        logger.warning("Using fallback image catalogue: %s", exc)
        models = _fallback_catalog()
    lookup = _catalog_lookup(models)
    selected = None
    first = args[0].lower()
    if first in lookup:
        selected = lookup[first]
        args.pop(0)
    topic = " ".join(args).strip()[:180]
    if not topic:
        await update.message.reply_text("Topic का नाम लिखें।")
        return
    prompt = (
        f"Accurate educational illustration about {topic}, NEET NCERT textbook style, "
        "cream background, dark green accents, scientifically recognizable, simple "
        "composition, high detail, no paragraphs, no table, no invented labels, minimal text"
    )
    priority_names = [
        "tongyi-mai/z-image-turbo",
        "microsoft/mai-image-2.5-flash",
        "lykon/dreamshaper-8-lcm",
        "black-forest-labs/flux.1-schnell",
        "amazon/nova-canvas-v1",
        "openai/gpt-image-2",
    ]
    by_name = {item["name"]: item for item in models}
    candidates = []
    if selected:
        candidates.append(selected)
    for name in priority_names:
        item = by_name.get(name)
        if item and item not in candidates:
            candidates.append(item)
    for item in models:
        if item not in candidates:
            candidates.append(item)
    candidates = candidates[:6]
    shown = selected["alias"] if selected else candidates[0]["alias"]
    wait = await update.message.reply_text(f"🎨 {topic} की image ({shown}) बन रही है…")
    errors = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(150, connect=20), follow_redirects=True) as client:
        for item in candidates:
            try:
                response = await client.get(
                    _pollinations_image_url(prompt, item["name"]),
                    headers=_pollinations_headers(),
                )
                response.raise_for_status()
                kind = response.headers.get("content-type", "").lower()
                if "image/" not in kind or not response.content or len(response.content) > 10 * 1024 * 1024:
                    raise RuntimeError("invalid image response")
                image = io.BytesIO(response.content)
                image.name = "study-" + item["alias"] + ".jpg"
                await update.message.reply_photo(
                    photo=image,
                    caption=f"🎨 {topic} • Model: {item['alias']}",
                )
                try:
                    await wait.delete()
                except Exception:
                    pass
                return
            except Exception as exc:
                detail = f"{item['alias']}: {str(exc)[:100]}"
                errors.append(detail)
                logger.warning("Image model failed: %s", detail)
    logger.error("All non-paid image models failed: %s", " | ".join(errors))
    await wait.edit_text("❌ सभी उपलब्ध non-paid image models fail हुए। Railway logs देखें।")


async def cmd_studynote(update, context):
    if not await check_bot_active(update,context): return
    topic=" ".join(context.args or []).strip()[:180]
    if not topic: await update.message.reply_text("इस्तेमाल: /studynote <topic>\nउदाहरण: /studynote fungi");return
    wait=await update.message.reply_text(f"📚 {topic} का readable study card बन रहा है…")
    try:
        card,notes=await study_notes.create(topic,quiz_module)
        await update.message.reply_photo(photo=card,caption=f"📚 {notes['title']}\n⚠️ NCERT से verify करें।")
        try: await wait.delete()
        except Exception: pass
    except Exception as exc:
        logger.exception("Study note failed");await wait.edit_text("❌ Study note नहीं बना। Gemini/Groq key और Railway logs जाँचें।\n"+str(exc)[:220])

HELP_TEXT = """
🤖 Telegram Quiz Bot

⚙️ Admin Controls:
/on — Bot ON
/off — Bot OFF
/broadcast <message> — सभी known groups में broadcast

👑 Premium:
/hub — Premium command center
/profile — VIP profile card
/dailychallenge — Daily 10Q challenge
/focuspro <minutes> — Focus timer
/focusstop — Stop focus

📚 Quiz & Study:
/quiz <topic> <number> — Quiz शुरू करें
/pyq <topic> <number> — PYQ-style quiz
/proquiz <topic> <number> — Ultra-level NCERT/PYQ/Assertion quiz
/aistatus — Gemini/Groq/OpenRouter fallback status
/pdfquiz <PDF name> <number> — PDF से quiz
/timer <15|30|45|60> — Quiz timer
/qtypes — VIP question formats और anti-repeat status
/neetquiz <topic> <number> — Hindi NEET-level quiz, बिना timer
/neetschedule HH:MM <topic> <number> — Daily timer-free NEET quiz
/neetschedules — NEET schedules देखें
/neetoff <id|all> — NEET schedule हटाएँ
/chatid — Current group Chat ID
/testupdate — Admin notification test
/owner, /founder, /parichay — Ashish Rathod और RATHOD HUB का परिचय

🔗 Account Link:
/link CODE — Rathod Hub account link

📊 Stats:
/leaderboard — Top 10 players
/myrank — अपनी rank और stats
/toptoday — आज के top scores
/liveboard — आज और इस सप्ताह के live scores
/mystats — XP और quiz stats
/resetscore — अपना score reset

📅 Daily Quiz:
/schedule <topic> <number> — रोज 9 PM quiz
/scheduleoff — Daily schedule बंद करें
/schedulelist — सभी schedules देखें
/scheduleoff <id|all> — schedule हटाएँ
/schedulereset — सभी schedules reset

📁 PDF Library:
/addfile — PDF/Document save करें
/files — Saved files देखें
/file <नाम> — File भेजें

🎵 Song:
/song <गाने का नाम> — Song search link
/song — Reply किए गए Telegram audio को दोबारा भेजें

🌟 Fun:
/image <topic> — Topic illustration
/studynote <topic> — Readable study card
/imagemodels — Image models
/shayari
/gm
/confess <message> — DM से confession
""".strip()

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    user    = update.effective_user
    chat_id = update.effective_chat.id
    db.ensure_user(user.id, chat_id, user.username, user.full_name)
    await update.message.reply_text(f"👋 Welcome, *{user.first_name}*!\n\n{HELP_TEXT}", parse_mode=ParseMode.MARKDOWN)

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.MARKDOWN)

async def _start_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE, style: str):
    """Start a quiz/PYQ with full error isolation so one bad legacy DB or Telegram
    permission never crashes the handler silently."""
    if not await check_bot_active(update, context):
        return
    try:
        user = update.effective_user
        chat_id = update.effective_chat.id
        args = context.args or []
        cmd = "/quiz" if style == "quiz" else "/pyq"

        if len(args) < 2:
            await update.message.reply_text(f"Usage: `{cmd} <topic> <number>`", parse_mode=ParseMode.MARKDOWN)
            return

        try:
            count = int(args[-1])
        except ValueError:
            await update.message.reply_text("❗ Last argument must be a number.")
            return
        if not (1 <= count <= 50):
            await update.message.reply_text("❗ Number must be between 1 and 50.")
            return

        topic = " ".join(args[:-1]).strip()
        if not topic:
            await update.message.reply_text("❗ Topic खाली नहीं हो सकता।")
            return

        if user.id in quiz_module.active_sessions:
            await update.message.reply_text("⚠️ You already have an active quiz running.")
            return

        # This now works with migrated legacy scores.db files.
        db.ensure_user(user.id, chat_id, user.username, user.full_name)
        timer = db.get_group_timer(chat_id)
        wait_msg = await update.message.reply_text(
            f"⏳ Generating *{count}* questions on *{topic}*…",
            parse_mode=ParseMode.MARKDOWN,
        )

        try:
            questions = await quiz_module.generate_questions(topic, count, style)
        except Exception as exc:
            logger.exception("Question generation failed for %s topic=%r count=%s", style, topic, count)
            await wait_msg.edit_text(
                "❌ Questions generate नहीं हो पाए।\n"
                f"कारण: {str(exc)[:350]}"
            )
            return

        if not questions:
            await wait_msg.edit_text("❌ कोई question generate नहीं हुआ।")
            return

        actual = len(questions)
        try:
            await wait_msg.delete()
        except Exception:
            pass

        label = "📝 PYQ Quiz" if style == "pyq" else "📚 Quiz"
        bot = context.bot

        if chat_id < 0:
            session = quiz_module.start_group_session(chat_id, questions, f"{topic} ({label})", timer)
            await update.message.reply_text(
                f"👥 Group {label} starting!\nTopic: {topic}\nQuestions: {actual}",
                parse_mode=ParseMode.MARKDOWN,
            )
            await quiz_module.send_group_question(bot, session)
            if not session.get("current_poll_id"):
                quiz_module.group_sessions.pop(chat_id, None)
                await update.message.reply_text(
                    "❌ Quiz poll Telegram में send नहीं हो पाया। Bot को इस group में Polls भेजने की permission दें।"
                )
                return
            task = asyncio.create_task(quiz_module._advance_group_after_timeout(bot, chat_id, 0))
            session["advance_job"] = task
        else:
            session = quiz_module.start_session(user.id, chat_id, questions, topic, style, timer)
            await update.message.reply_text(
                f"👤 {label} starting!\nTopic: {topic}\nQuestions: {actual}",
                parse_mode=ParseMode.MARKDOWN,
            )
            await quiz_module.send_question(bot, session)
            if not session.get("current_poll_id"):
                quiz_module.active_sessions.pop(user.id, None)
                await update.message.reply_text(
                    "❌ Quiz poll भेजा नहीं जा सका। Bot की Telegram permission/check करें।"
                )
                return
            task = asyncio.create_task(quiz_module._advance_after_timeout(bot, user.id, 0))
            session["advance_job"] = task

    except Exception as exc:
        logger.exception("QUIZ HANDLER FAILED: style=%s", style)
        try:
            if update.effective_message:
                await update.effective_message.reply_text(
                    "❌ Quiz start करते समय error आया।\n"
                    f"कारण: {str(exc)[:350]}"
                )
        except Exception:
            logger.exception("Failed to send quiz error message")

async def cmd_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _start_quiz(update, context, style="quiz")

async def cmd_pyq(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _start_quiz(update, context, style="pyq")

async def cmd_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    chat_id = update.effective_chat.id
    await update.message.reply_text(leaderboard.format_leaderboard(chat_id), parse_mode=ParseMode.MARKDOWN)

async def cmd_myrank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    user = update.effective_user
    chat_id = update.effective_chat.id
    await update.message.reply_text(leaderboard.format_my_rank(user.id, chat_id), parse_mode=ParseMode.MARKDOWN)

async def cmd_liveboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context):
        return
    if update.effective_chat.type not in ("group", "supergroup"):
        await update.message.reply_text("यह command quiz वाले group में इस्तेमाल करें।")
        return
    result = await asyncio.to_thread(supabase_sync.get_live_board, update.effective_chat.id)
    if not result.get("success"):
        await update.message.reply_text("⚠️ Live leaderboard अभी उपलब्ध नहीं है। Admin Supabase setup और Railway logs जाँचें।")
        return
    def section(title, rows):
        lines = [title]
        for pos, row in enumerate(rows, 1):
            name = str(row.get("name") or "Telegram User").replace("\n", " ")[:80]
            lines.append(f"{pos}. {name} — {int(row.get('xp') or 0):+} XP | ✅ {int(row.get('correct') or 0)} ❌ {int(row.get('wrong') or 0)}")
        return "\n".join(lines) if rows else title + "\nअभी कोई answer दर्ज नहीं हुआ।"
    await update.message.reply_text(section("📅 आज का Top 10 (IST)", result.get("today") or []) + "\n\n" + section("🏆 इस सप्ताह का Top 10", result.get("week") or []) + "\n\n🔄 नया सप्ताह हर सोमवार 12:00 AM IST से।")

async def cmd_toptoday(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    chat_id = update.effective_chat.id
    await update.message.reply_text(leaderboard.format_today_top(chat_id), parse_mode=ParseMode.MARKDOWN)

async def cmd_resetscore(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    user = update.effective_user
    chat_id = update.effective_chat.id
    db.reset_score(user.id, chat_id)
    await update.message.reply_text(f"🔄 *{user.first_name}*, your score has been reset.", parse_mode=ParseMode.MARKDOWN)

async def cmd_timer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    chat_id = update.effective_chat.id
    args = context.args or []
    if not args or not args[0].isdigit() or int(args[0]) not in {15, 30, 45, 60}:
        await update.message.reply_text("Usage: `/timer 15|30|45|60`", parse_mode=ParseMode.MARKDOWN)
        return
    db.set_group_timer(chat_id, int(args[0]))
    await update.message.reply_text(f"✅ Timer set to *{args[0]}s", parse_mode=ParseMode.MARKDOWN)

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    if not update.message or not update.message.voice:
        return

    wait_msg = await update.message.reply_text("🎙 Voice सुन रहा हूँ…")
    try:
        voice = update.message.voice
        tg_file = await context.bot.get_file(voice.file_id)
        audio_bytes = bytes(await tg_file.download_as_bytearray())
        reply = await generate_voice_response(audio_bytes)
        await wait_msg.edit_text(f"🎙 आपने कहा:\n\n{reply}")
    except Exception as exc:
        logger.error("Voice processing failed: %s", exc)
        await wait_msg.edit_text(
            "❌ Voice process नहीं हो पाई। Gemini API/voice format की समस्या हो सकती है।"
        )

async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    chat_id = update.effective_chat.id
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("इस्तेमाल: `/schedule <topic> <number>`", parse_mode=ParseMode.MARKDOWN)
        return
    try:
        count = int(args[-1])
    except ValueError:
        await update.message.reply_text("❌ आखिरी argument questions की संख्या होनी चाहिए।")
        return
    if not 1 <= count <= 50:
        await update.message.reply_text("❌ Questions 1 से 50 के बीच रखें।")
        return
    topic = " ".join(args[:-1]).strip()
    if not topic:
        await update.message.reply_text("❌ Topic भी देना जरूरी है।")
        return
    sched_module.add_schedule(chat_id, topic, count)
    await update.message.reply_text(
        f"✅ Daily Quiz scheduled!\n📖 Topic: {topic}\n❓ Questions: {count}\n🕘 Time: 9:00 PM IST"
    )

async def cmd_scheduleoff(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    sched_module.remove_schedule(update.effective_chat.id)
    await update.message.reply_text("✅ Daily schedule बंद कर दिया गया है।")

async def cmd_schedulelist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    rows = db.get_all_schedules()
    chat_id = update.effective_chat.id
    row = next((r for r in rows if int(r["chat_id"]) == int(chat_id)), None)
    if not row:
        await update.message.reply_text("📋 इस chat में कोई daily quiz scheduled नहीं है।")
        return
    await update.message.reply_text(
        f"📋 Daily Quiz\n📖 Topic: {row['topic']}\n❓ Questions: {row['count']}\n🕘 9:00 PM IST"
    )

async def on_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    answer = update.poll_answer
    if not answer.option_ids: return
    selected = answer.option_ids[0]
    if answer.poll_id in quiz_module.poll_to_user:
        await quiz_module.handle_poll_answer(
            context.bot,
            answer.user.id,
            answer.poll_id,
            selected,
            username=answer.user.username or "",
            name=answer.user.full_name or (answer.user.first_name or "Telegram User"),
        )
    elif answer.poll_id in quiz_module.poll_to_chat:
        chat_id = quiz_module.poll_to_chat[answer.poll_id]
        name = answer.user.full_name or "User"
        username = answer.user.username or ""
        await quiz_module.handle_group_poll_answer(context.bot, chat_id, answer.user.id, name, username, answer.poll_id, selected)

async def cmd_song(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Search YouTube and send a small audio file in private chats or groups."""
    if not await check_bot_active(update, context):
        return

    if not update.message:
        return

    song_name = " ".join(context.args or []).strip()
    if not song_name:
        await update.message.reply_text("❌ इस्तेमाल: /song <गाने का नाम>")
        return

    chat_id = update.effective_chat.id
    msg = await update.message.reply_text("🎵 गाना ढूँढा जा रहा है…")
    temp_dir = tempfile.mkdtemp(prefix="telegram_song_")

    # Railway must provide ffmpeg/ffprobe because yt-dlp uses them for MP3 conversion.
    # nixpacks.toml installs ffmpeg during Railway build.
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    if not ffmpeg_path or not ffprobe_path:
        await msg.edit_text(
            "❌ Song system setup error: Railway में ffmpeg/ffprobe नहीं मिला।\n\n"
            "Deploy को नया build देकर फिर कोशिश करें।"
        )
        shutil.rmtree(temp_dir, ignore_errors=True)
        return

    # Convert to MP3 with ffmpeg so Telegram receives a predictable file.
    # 96 kbps keeps most normal songs comfortably below the Bot API upload limit.
    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 1,
        "restrictfilenames": True,
        "default_search": "ytsearch1",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "96",
        }],
        "postprocessor_args": ["-vn"],
        "ffmpeg_location": ffmpeg_path,
    }

    try:
        def download_audio():
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"ytsearch1:{song_name}", download=True)
                entries = info.get("entries") or []
                if not entries:
                    raise RuntimeError("गाना नहीं मिला।")
                item = entries[0]
                video_id = item.get("id")
                if not video_id:
                    raise RuntimeError("YouTube result का ID नहीं मिला।")
                # FFmpegExtractAudio changes the extension to .mp3.
                audio_path = os.path.join(temp_dir, f"{video_id}.mp3")
                if not os.path.exists(audio_path):
                    # Some extractors return a different filename; find the converted MP3.
                    mp3s = [
                        os.path.join(temp_dir, name)
                        for name in os.listdir(temp_dir)
                        if name.lower().endswith(".mp3")
                    ]
                    if not mp3s:
                        raise RuntimeError("ऑडियो कन्वर्ट नहीं हो पाया। Railway में ffmpeg उपलब्ध नहीं है।")
                    audio_path = mp3s[0]
                return audio_path, item

        loop = asyncio.get_running_loop()
        audio_file, info = await loop.run_in_executor(None, download_audio)

        if not audio_file or not os.path.exists(audio_file):
            raise RuntimeError("ऑडियो फ़ाइल डाउनलोड नहीं हुई।")

        size_mb = os.path.getsize(audio_file) / (1024 * 1024)
        if size_mb > 49:
            raise RuntimeError("ऑडियो 49 MB से बड़ा है; छोटा/दूसरा version आज़माएँ।")

        title = (info.get("title") or song_name).strip()[:64]
        artist = (info.get("artist") or info.get("uploader") or "").strip()[:64]

        with open(audio_file, "rb") as audio:
            await context.bot.send_audio(
                chat_id=chat_id,
                audio=audio,
                caption=f"🎧 {title}",
                title=title,
                performer=artist or None,
            )
        await msg.delete()

    except Exception as exc:
        logger.exception("Song error")
        await msg.edit_text(
            "❌ गाना भेजा नहीं जा सका।\n"
            f"कारण: {str(exc)[:220]}"
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)



async def handle_normal_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    if update.effective_chat.type in ['group', 'supergroup'] and update.message and update.message.text:
        user = update.effective_user
        db.ensure_user(user.id, update.effective_chat.id, user.username, user.first_name)
        db.add_xp(user.id, update.effective_chat.id, 1)
        text = update.message.text.casefold()
        owner_questions = (
            "owner kaun", "founder kaun", "ashish rathod kaun",
            "admin ka parichay", "owner ka parichay", "founder ka parichay",
            "राठौड़ हब के मालिक", "फाउंडर कौन", "ओनर कौन",
        )
        if any(phrase in text for phrase in owner_questions):
            await update.message.reply_text(
                OWNER_INTRO, parse_mode=ParseMode.MARKDOWN
            )

async def cmd_mystats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    if update.effective_chat.type == 'private':
        await update.message.reply_text("❌ कृपया इसे ग्रुप में यूज़ करें!")
        return
    user = db.get_user(update.effective_user.id, update.effective_chat.id)
    if not user:
        await update.message.reply_text("❌ कोई रिकॉर्ड नहीं मिला!")
        return
    xp = user.get('xp', 0)
    level = xp // 100
    stats_text = f"📊 *GAMING STATS*\n\n🔹 *Level:* {level}\n✨ *Total XP:* {xp} XP\n🏆 *Total Quiz Score:* {user.get('total_score', 0)}\n"
    await update.message.reply_text(stats_text, parse_mode=ParseMode.MARKDOWN)

async def _post_init(application: Application):
    vip_scheduler.init_scheduler(application)
    neet_hindi.init_scheduler(application)
    app_update_notifier.init(application)
    await premium_hub.init_commands(application)
    await rathod_ai.install(application, db, quiz_module, vip_commands, ADMIN_IDS)



async def cmd_confess(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    if update.effective_chat.type != 'private':
        await update.message.reply_text("🤫 यह कमांड सिर्फ मेरे DM में काम करता है!")
        return
    confession_text = " ".join(context.args)
    if not confession_text:
        await update.message.reply_text("❌ इस्तेमाल का तरीका: /confess <मैसेज>")
        return
    group_id = db.get_latest_group_for_user(update.effective_user.id)
    if not group_id:
        await update.message.reply_text("❌ पहले मेन ग्रुप में एक मैसेज भेजें!")
        return
    try:
        await context.bot.send_message(chat_id=group_id, text=f"🤫 *New Confession:*\n\n{confession_text}", parse_mode=ParseMode.MARKDOWN)
        await update.message.reply_text("✅ मैसेज भेज दिया गया है!")
    except Exception:
        await update.message.reply_text("❌ मैसेज भेजने में दिक्कत आई।")

async def cmd_gm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    await update.message.reply_text("Good Morning! ☀️ उठो और आज के दिन को शानदार बनाओ!")

async def cmd_lovememe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    await update.message.reply_photo(photo="https://i.pinimg.com/736x/2b/9a/99/2b9a99ea7035ce4a25501314ecf1489e.jpg", caption="For you! ❤️")

async def cmd_shayari(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_bot_active(update, context): return
    await update.message.reply_text("चाँदनी चाँद से होती है, सितारों से नहीं... ❤️")

def main():
    if not config.TELEGRAM_BOT_TOKEN:
        sys.exit(1)

    db.init_db()
    db.init_pdf_db()

    # Verify Gemini key but don't crash if it's missing or invalid
    try:
        verify_gemini_key()
    except Exception as e:
        logger.warning("Gemini key verification failed at startup: %s", e)

    try:
        verify_groq_keys()
    except Exception as e:
        logger.warning("Groq key verification failed at startup: %s", e)

    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).post_init(_post_init).build()

    # Observe groups before normal handlers; use private chat only for support relay and linking.
    app.add_handler(TypeHandler(Update, observe_group), group=-200)
    app.add_handler(TypeHandler(Update, private_support_relay), group=-100)

    # Admin Control Handlers
    app.add_handler(CommandHandler("on", cmd_bot_on))
    app.add_handler(CommandHandler("off", cmd_bot_off))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))

    # Link Handler
    app.add_handler(CommandHandler("link", cmd_link))

    # Core & Quiz Handlers
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler(["owner", "founder", "parichay"], cmd_owner_intro))
    app.add_handler(CommandHandler("qtypes", cmd_qtypes))
    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(CommandHandler("testupdate", cmd_testupdate))
    app.add_handler(CommandHandler("quiz", cmd_quiz))
    app.add_handler(CommandHandler("pyq", cmd_pyq))
    app.add_handler(CommandHandler("neetquiz", neet_hindi.cmd_neetquiz))
    app.add_handler(CommandHandler("neetschedule", neet_hindi.cmd_neetschedule))
    app.add_handler(CommandHandler("neetschedules", neet_hindi.cmd_neetschedules))
    app.add_handler(CommandHandler("neetoff", neet_hindi.cmd_neetoff))
    app.add_handler(CommandHandler("proquiz", lambda u,c: vip_commands.cmd_proquiz(u,c,quiz_module,db)))
    app.add_handler(CommandHandler("aistatus", multi_provider.cmd_aistatus))
    app.add_handler(CommandHandler("hub", lambda u,c: premium_hub.cmd_hub(u,c,db,leaderboard)))
    app.add_handler(CommandHandler("premium", lambda u,c: premium_hub.cmd_hub(u,c,db,leaderboard)))
    app.add_handler(CommandHandler("profile", lambda u,c: premium_hub.cmd_profile(u,c,db,leaderboard)))
    app.add_handler(CommandHandler("dailychallenge", lambda u,c: premium_hub.cmd_dailychallenge(u,c,quiz_module,db,vip_commands)))
    app.add_handler(CommandHandler("focuspro", premium_hub.cmd_focuspro))
    app.add_handler(CommandHandler("focusstop", premium_hub.cmd_focusstop))
    app.add_handler(CallbackQueryHandler(lambda u,c: premium_hub.handle_button(u,c,db,leaderboard,quiz_module),pattern="^rh_"))
    app.add_handler(CommandHandler("pdfquiz", cmd_pdfquiz))
    app.add_handler(CommandHandler("leaderboard", cmd_leaderboard))
    app.add_handler(CommandHandler("myrank", cmd_myrank))
    app.add_handler(CommandHandler("toptoday", cmd_toptoday))
    app.add_handler(CommandHandler("liveboard", cmd_liveboard))
    app.add_handler(CommandHandler("resetscore", cmd_resetscore))
    app.add_handler(CommandHandler("timer", cmd_timer))
    app.add_handler(CommandHandler("schedule", vip_scheduler.cmd_schedule))
    app.add_handler(CommandHandler("scheduleoff", vip_scheduler.cmd_scheduleoff))
    app.add_handler(CommandHandler("schedulelist", vip_scheduler.cmd_schedulelist))
    app.add_handler(CommandHandler("schedulereset", vip_scheduler.cmd_schedulereset))


    # Study handlers
    app.add_handler(CommandHandler("image", cmd_image))
    app.add_handler(CommandHandler("studynote", cmd_studynote))
    app.add_handler(CommandHandler("imagemodels", cmd_imagemodels))

    # Fun handlers
    app.add_handler(CommandHandler("shayari", cmd_shayari))
    app.add_handler(CommandHandler("gm", cmd_gm))
    app.add_handler(CommandHandler("lovememe", cmd_lovememe))
    app.add_handler(CommandHandler("confess", cmd_confess))
    app.add_handler(CommandHandler("song", cmd_song))
    app.add_handler(CommandHandler("mystats", cmd_mystats))

    app.add_handler(MessageHandler(filters.VOICE, handle_voice))

    # PDF File Manager Handlers (Placed before normal message handler)
    addfile_conv = ConversationHandler(
        entry_points=[CommandHandler('addfile', addfile_start)],
        states={
            WAITING_FOR_FILE: [MessageHandler(filters.Document.ALL, addfile_receive_file)],
            WAITING_FOR_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, addfile_receive_name)]
        },
        fallbacks=[CommandHandler('cancel', addfile_cancel)]
    )
    app.add_handler(addfile_conv)
    app.add_handler(CommandHandler('file', send_file))
    app.add_handler(CommandHandler('files', list_files))

    # General Handlers
    app.add_handler(MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, announce_left_member))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_normal_message))
    app.add_handler(PollAnswerHandler(on_poll_answer))
    app.add_error_handler(error_handler)

    logger.info("Bot polling with Gemini + Groq failover + voice processing active …")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == "__main__":
    main()
