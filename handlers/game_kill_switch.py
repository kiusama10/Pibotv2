"""Emergency owner-only shutdown for active games in configured Juegos y Casino topics.

The command cancels open/active wagers and refunds every stake that was actually
reserved. It deliberately does not touch auctions, Pokémon, SAO-CB, or history.
"""
from telegram import Update
from telegram.ext import ContextTypes

from src.config import COMUNIDADES, KIU_ROOT_ID, KIU_ROOT_USERNAME
from src.database.database import _get_connection, _put_connection


def _is_kiu(user) -> bool:
    """Strict owner check: BotMasters/admins are not allowed to use this command."""
    if not user:
        return False
    if KIU_ROOT_ID:
        return user.id == KIU_ROOT_ID
    return bool(KIU_ROOT_USERNAME and (user.username or "").lower() == KIU_ROOT_USERNAME.lower())


def _game_locations():
    locations = set()
    for community in COMUNIDADES:
        chat_id = community.get("id_comunidad")
        thread_id = (community.get("temas") or {}).get("theme_juegosYcasino")
        if chat_id is not None and thread_id is not None:
            locations.add((int(chat_id), int(thread_id)))
    return sorted(locations)


def _location_clause(locations, chat_column="chat_id", thread_column="thread_id"):
    if not locations:
        return "FALSE", []
    clauses = []
    params = []
    for chat_id, thread_id in locations:
        clauses.append(
            f"({chat_column}=%s AND COALESCE({thread_column},0)=COALESCE(%s,0))"
        )
        params.extend((chat_id, thread_id))
    return "(" + " OR ".join(clauses) + ")", params


def _credit(cursor, user_id, amount):
    if amount <= 0:
        return
    cursor.execute(
        "UPDATE usuarios_tb SET saldo=saldo+%s WHERE id_user=%s",
        (int(amount), int(user_id)),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"No se pudo devolver el saldo al usuario {user_id}")


async def matar_juegos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner-only emergency shutdown for all wager games in configured game topics."""
    user = update.effective_user
    msg = update.effective_message
    if not _is_kiu(user):
        if msg:
            await msg.reply_text("⛔ Este comando está reservado al propietario del bot.")
        return

    locations = _game_locations()
    if not locations:
        return await msg.reply_text("⚠️ No encontré temas de Juegos y Casino configurados.")

    where, params = _location_clause(locations)
    counts = {
        "apuestas_dados": 0,
        "combates": 0,
        "desafios_pendientes": 0,
        "dardos_boliche_aliados": 0,
        "triple": 0,
        "blackjack": 0,
        "tortugas": 0,
        "batalla_naval": 0,
        "gato": 0,
    }
    affected_locations = set()
    conn = _get_connection()

    try:
        c = conn.cursor()

        # Apuestas de dados PvP: refund only rows whose two stakes are still reserved.
        c.execute(
            f"""SELECT apuesta_id,chat_id,thread_id,apostador_id,rival_id,cantidad
                FROM apuestas_casino_tb
                WHERE estado='reservada' AND {where}
                FOR UPDATE""",
            params,
        )
        for wager_id, chat_id, thread_id, user_a, user_b, stake in c.fetchall():
            _credit(c, user_a, stake)
            _credit(c, user_b, stake)
            c.execute(
                """UPDATE apuestas_casino_tb
                   SET estado='liquidada',resultado='cancelada',
                       fecha_resolucion=CURRENT_TIMESTAMP
                   WHERE apuesta_id=%s AND estado='reservada'""",
                (wager_id,),
            )
            if c.rowcount != 1:
                raise RuntimeError(f"No se pudo cerrar la apuesta {wager_id}")
            counts["apuestas_dados"] += 1
            affected_locations.add((chat_id, thread_id))

        # Turn-based combat: refund both reserved stakes and close atomically.
        combat_where, combat_params = _location_clause(
            locations, "chat_id", "message_thread_id"
        )
        c.execute(
            f"""SELECT id_combate,chat_id,message_thread_id,id_atacante,
                       id_defensor,apuesta
                FROM combates_tb
                WHERE estado='activo' AND {combat_where}
                FOR UPDATE""",
            combat_params,
        )
        for combat_id, chat_id, thread_id, attacker, defender, stake in c.fetchall():
            c.execute(
                """UPDATE combates_tb SET estado='cancelado'
                   WHERE id_combate=%s AND estado='activo'""",
                (combat_id,),
            )
            if c.rowcount != 1:
                raise RuntimeError(f"No se pudo cerrar el combate {combat_id}")
            _credit(c, attacker, stake)
            _credit(c, defender, stake)
            counts["combates"] += 1
            affected_locations.add((chat_id, thread_id))

        # Darts, bowling and allies are held in memory; refund each player's entry.
        from handlers import emoji_party_games as emoji_games
        emoji_snapshots = []
        for key, game in list(emoji_games._GAMES.items()):
            if key not in locations or game.get("status") == "finished":
                continue
            for player_id in game.get("players", {}):
                _credit(c, player_id, game["stake"])
            emoji_snapshots.append((key, game))
            counts["dardos_boliche_aliados"] += 1
            affected_locations.add(key)

        # Old Triple bets have already deducted the stake; new picker sessions have not.
        c.execute(
            f"""SELECT user_id,chat_id,thread_id,stake
                FROM triple_dice_bets_tb WHERE {where} FOR UPDATE""",
            params,
        )
        for player_id, chat_id, thread_id, stake in c.fetchall():
            _credit(c, player_id, stake)
            c.execute("DELETE FROM triple_dice_bets_tb WHERE user_id=%s", (player_id,))
            counts["triple"] += 1
            affected_locations.add((chat_id, thread_id))

        c.execute(
            f"""UPDATE triple_dice_ui_tb
                SET status='cancelled',resolved_at=NOW()
                WHERE status='open' AND {where}
                RETURNING chat_id,thread_id""",
            params,
        )
        ui_sessions = c.fetchall()
        if ui_sessions:
            counts["triple"] += len(ui_sessions)
            affected_locations.update((chat_id, thread_id) for chat_id, thread_id in ui_sessions)

        # Blackjack: every row in blackjack_players_tb represents a reserved entry.
        c.execute(
            f"""SELECT game_id,chat_id,thread_id,stake,status
                FROM blackjack_games_tb
                WHERE status IN ('waiting','active') AND {where}
                FOR UPDATE""",
            params,
        )
        for game_id, chat_id, thread_id, stake, status in c.fetchall():
            c.execute(
                "SELECT user_id FROM blackjack_players_tb WHERE game_id=%s FOR UPDATE",
                (game_id,),
            )
            for (player_id,) in c.fetchall():
                _credit(c, player_id, stake)
            c.execute(
                """UPDATE blackjack_games_tb SET status='cancelled',updated_at=NOW()
                   WHERE game_id=%s AND status=%s""",
                (game_id, status),
            )
            if c.rowcount != 1:
                raise RuntimeError(f"No se pudo cerrar Blackjack {game_id}")
            counts["blackjack"] += 1
            affected_locations.add((chat_id, thread_id))

        # Turtle races: each participant has already paid their entry.
        c.execute(
            f"""SELECT game_id,chat_id,thread_id,stake,status
                FROM turtle_games_tb
                WHERE status IN ('waiting','active') AND {where}
                FOR UPDATE""",
            params,
        )
        for game_id, chat_id, thread_id, stake, status in c.fetchall():
            c.execute(
                "SELECT user_id FROM turtle_players_tb WHERE game_id=%s FOR UPDATE",
                (game_id,),
            )
            for (player_id,) in c.fetchall():
                _credit(c, player_id, stake)
            c.execute(
                """UPDATE turtle_games_tb SET status='cancelled',updated_at=NOW()
                   WHERE game_id=%s AND status=%s""",
                (game_id, status),
            )
            if c.rowcount != 1:
                raise RuntimeError(f"No se pudo cerrar la carrera {game_id}")
            counts["tortugas"] += 1
            affected_locations.add((chat_id, thread_id))

        # Naval: open challenges have no reservation; placing/active games do.
        c.execute(
            f"""SELECT game_id,chat_id,thread_id,creator_id,opponent_id,bet,status
                FROM naval_games_tb
                WHERE status IN ('open','placing','active') AND {where}
                FOR UPDATE""",
            params,
        )
        for game_id, chat_id, thread_id, creator, opponent, stake, status in c.fetchall():
            if status in ("placing", "active"):
                _credit(c, creator, stake)
                if opponent is not None:
                    _credit(c, opponent, stake)
            c.execute(
                """UPDATE naval_games_tb SET status='cancelled',finished_at=NOW()
                   WHERE game_id=%s AND status=%s""",
                (game_id, status),
            )
            if c.rowcount != 1:
                raise RuntimeError(f"No se pudo cerrar Batalla Naval {game_id}")
            counts["batalla_naval"] += 1
            affected_locations.add((chat_id, thread_id))

        # Gato: only accepted/active matches have reserved both players' stakes.
        c.execute(
            f"""SELECT game_id,chat_id,thread_id,creator_id,opponent_id,bet,status
                FROM gato_games_tb
                WHERE status IN ('open','active') AND {where}
                FOR UPDATE""",
            params,
        )
        for game_id, chat_id, thread_id, creator, opponent, stake, status in c.fetchall():
            if status == "active":
                _credit(c, creator, stake)
                if opponent is not None:
                    _credit(c, opponent, stake)
            c.execute(
                """UPDATE gato_games_tb SET status='cancelled',finished_at=NOW()
                   WHERE game_id=%s AND status=%s""",
                (game_id, status),
            )
            if c.rowcount != 1:
                raise RuntimeError(f"No se pudo cerrar Gato {game_id}")
            counts["gato"] += 1
            affected_locations.add((chat_id, thread_id))

        conn.commit()

    except Exception as exc:
        conn.rollback()
        print(f"[GAME KILL SWITCH] {type(exc).__name__}: {exc}")
        return await msg.reply_text(
            "⚠️ No pude cerrar los juegos de forma segura. "
            "La operación de base de datos se revirtió y no se confirmó ningún reembolso parcial."
        )
    finally:
        _put_connection(conn)

    # Clear in-memory games only after the database transaction succeeds.
    from handlers.theme_juegosYcasino import active_bets, _bet_key
    for key, bet in list(active_bets.items()):
        if key in locations:
            affected_locations.add(key)
            if bet.get("rival_id") is None:
                counts["apuestas_dados"] += 1
            active_bets.pop(key, None)

    from handlers.battles import pending_challenges
    for owner_id, challenge in list(pending_challenges.items()):
        location = (
            challenge.get("chat_id"),
            challenge.get("message_thread_id"),
        )
        if location in locations:
            affected_locations.add(location)
            counts["desafios_pendientes"] += 1
            pending_challenges.pop(owner_id, None)

    for key, game in emoji_snapshots:
        if emoji_games._GAMES.get(key) is game:
            game["status"] = "finished"
            emoji_games._GAMES.pop(key, None)

    total = sum(counts.values())
    details = [
        f"🎲 Apuestas de dados: {counts['apuestas_dados']}",
        f"⚔️ Combates: {counts['combates']}",
        f"📨 Desafíos pendientes: {counts['desafios_pendientes']}",
        f"🎯 Dardos/Boliche/Aliados: {counts['dardos_boliche_aliados']}",
        f"🎲 Triple: {counts['triple']}",
        f"🃏 Blackjack: {counts['blackjack']}",
        f"🐢 Carreras de tortugas: {counts['tortugas']}",
        f"🚢 Batalla Naval: {counts['batalla_naval']}",
        f"🐱 Gato: {counts['gato']}",
    ]
    result = (
        "🛑 **CIERRE DE EMERGENCIA**\n\n"
        f"Juegos cerrados: **{total}**\n"
        "Las apuestas que estaban reservadas fueron devueltas.\n\n"
        + "\n".join(details)
    )

    for chat_id, thread_id in sorted(affected_locations, key=lambda item: (item[0], item[1] or 0)):
        if (chat_id, thread_id) == (
            update.effective_chat.id,
            getattr(msg, "message_thread_id", None),
        ):
            continue
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text="🛑 Kiu cerró los juegos activos por mantenimiento. "
                     "Las apuestas reservadas fueron devueltas.",
            )
        except Exception as exc:
            print(f"[GAME KILL SWITCH] Aviso no enviado a {chat_id}/{thread_id}: {exc}")

    await msg.reply_text(result, parse_mode="Markdown")
