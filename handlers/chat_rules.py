"""Comandos para consultar y administrar las reglas de cada chat."""
from telegram import Update
from telegram.ext import ContextTypes

from src.database.database import _get_connection, _put_connection
from src.config import BOTMASTER_IDS, KIU_ROOT_ID


def ensure_rules_table() -> None:
    conn = _get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS chat_rules_tb (
                    chat_id BIGINT PRIMARY KEY,
                    rules_text TEXT NOT NULL,
                    updated_by BIGINT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _put_connection(conn)


def _get_rules(chat_id: int):
    conn = _get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT rules_text FROM chat_rules_tb WHERE chat_id = %s", (chat_id,))
            row = cur.fetchone()
            return row[0] if row else None
    finally:
        _put_connection(conn)


def _save_rules(chat_id: int, user_id: int, rules_text: str) -> None:
    conn = _get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO chat_rules_tb (chat_id, rules_text, updated_by, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (chat_id) DO UPDATE
                SET rules_text = EXCLUDED.rules_text,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = NOW()
            """, (chat_id, rules_text, user_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _put_connection(conn)


async def rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Muestra las reglas configuradas para el chat actual."""
    message = update.effective_message
    chat = update.effective_chat
    if not message or not chat:
        return
    try:
        rules_text = _get_rules(chat.id)
        if not rules_text:
            await message.reply_text("📜 Todavía no se han configurado las reglas de este chat.")
            return
        await message.reply_text(rules_text, disable_web_page_preview=True)
    except Exception as exc:
        print(f"[RULES] Error al consultar reglas: {type(exc).__name__}: {exc}")
        await message.reply_text("⚠️ No pude consultar las reglas en este momento.")


async def set_rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Uso: /st rules texto de las reglas. Solo administradores del chat o BotMaster."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not message or not chat or not user:
        return

    if not context.args or context.args[0].lower() != "rules":
        await message.reply_text("Uso: /st rules texto completo de las reglas")
        return

    is_authorized = user.id in BOTMASTER_IDS or (KIU_ROOT_ID and user.id == KIU_ROOT_ID)
    if not is_authorized:
        try:
            member = await context.bot.get_chat_member(chat.id, user.id)
            is_authorized = member.status in ("administrator", "creator")
        except Exception as exc:
            print(f"[RULES] No se pudo verificar administrador: {type(exc).__name__}: {exc}")

    if not is_authorized:
        await message.reply_text("❌ Solo los administradores del grupo pueden modificar las reglas.")
        return

    rules_text = message.text.partition(" ")[2].strip()
    if rules_text.lower().startswith("rules"):
        rules_text = rules_text[5:].strip()
    if not rules_text:
        await message.reply_text(
            "✏️ Escribe las reglas después del comando.\n\n"
            "Ejemplo:\n/st rules 1. Respeta a los demás.\n2. No envíes mensajes privados sin consentimiento."
        )
        return
    if len(rules_text) > 3900:
        await message.reply_text("⚠️ Las reglas no pueden superar los 3900 caracteres.")
        return

    try:
        _save_rules(chat.id, user.id, rules_text)
        await message.reply_text("✅ Reglas actualizadas. Ya están disponibles con /rules.")
    except Exception as exc:
        print(f"[RULES] Error al guardar reglas: {type(exc).__name__}: {exc}")
        await message.reply_text("⚠️ No pude guardar las reglas. Inténtalo de nuevo.")
