"""Persistent Telegram file_id cache for local photos and animations.

A local asset is uploaded once. Its Telegram file_id is stored in PostgreSQL and
reused on later sends, including after a Render restart or redeploy.
"""
from __future__ import annotations

import asyncio
import hashlib
import os

from telegram import InputMediaAnimation, InputMediaPhoto
from telegram.error import BadRequest

from src.database.database import (
    delete_telegram_media_file_id,
    get_telegram_media_file_id,
    save_telegram_media_file_id,
)

_HASH_CACHE: dict[str, tuple[int, int, str]] = {}
# Respaldo en memoria: evita volver a subir archivos si PostgreSQL falla
# temporalmente durante la ejecución actual del bot.
_FILE_ID_CACHE: dict[tuple[str, str], str] = {}
_ASSET_LOCKS: dict[str, asyncio.Lock] = {}


def _get_cached_file_id(cache_key: str, media_type: str):
    memory_key = (cache_key, media_type)
    file_id = _FILE_ID_CACHE.get(memory_key)
    if file_id:
        return file_id
    file_id = get_telegram_media_file_id(cache_key, media_type)
    if file_id:
        _FILE_ID_CACHE[memory_key] = file_id
    return file_id


def _remember_file_id(cache_key: str, media_type: str, file_id: str):
    if not file_id:
        return
    _FILE_ID_CACHE[(cache_key, media_type)] = file_id
    # La memoria ya protege esta ejecución aunque el guardado en PostgreSQL falle.
    save_telegram_media_file_id(cache_key, media_type, file_id)


def _forget_file_id(cache_key: str, media_type: str):
    _FILE_ID_CACHE.pop((cache_key, media_type), None)
    delete_telegram_media_file_id(cache_key)


def _asset_cache_key(path: str, media_type: str) -> str:
    """Hash file contents; memoize by file size/mtime during this process."""
    real_path = os.path.realpath(path)
    stat = os.stat(real_path)
    signature = (int(stat.st_size), int(stat.st_mtime_ns))
    cached = _HASH_CACHE.get(real_path)
    if cached and cached[:2] == signature:
        digest = cached[2]
    else:
        hasher = hashlib.sha256()
        with open(real_path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                hasher.update(chunk)
        digest = hasher.hexdigest()
        _HASH_CACHE[real_path] = (signature[0], signature[1], digest)
    return f"{media_type}:{digest}"


def _message_file_id(message, media_type: str):
    if media_type == "photo":
        photos = getattr(message, "photo", None) or []
        return photos[-1].file_id if photos else None
    animation = getattr(message, "animation", None)
    return getattr(animation, "file_id", None) if animation else None


def _is_invalid_cached_file_id(exc: BadRequest) -> bool:
    message = str(exc).lower()
    return any(token in message for token in (
        "wrong file identifier",
        "file_id_invalid",
        "file identifier is not valid",
        "wrong file_id",
        "file id is invalid",
    ))


def _lock_for(cache_key: str) -> asyncio.Lock:
    lock = _ASSET_LOCKS.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        _ASSET_LOCKS[cache_key] = lock
    return lock


async def send_local_media(
    bot,
    chat_id: int,
    path: str,
    media_type: str,
    **kwargs,
):
    """Send a local photo/GIF using a cached file_id when available."""
    if media_type not in ("photo", "animation"):
        raise ValueError("media_type must be 'photo' or 'animation'")

    cache_key = _asset_cache_key(path, media_type)
    async with _lock_for(cache_key):
        file_id = get_telegram_media_file_id(cache_key, media_type)
        if file_id:
            try:
                if media_type == "photo":
                    return await bot.send_photo(chat_id=chat_id, photo=file_id, **kwargs)
                return await bot.send_animation(chat_id=chat_id, animation=file_id, **kwargs)
            except BadRequest as exc:
                if not _is_invalid_cached_file_id(exc):
                    raise
                delete_telegram_media_file_id(cache_key)
                print("[MEDIA CACHE] Telegram rechazó un file_id; se volverá a subir el recurso.")

        with open(path, "rb") as source:
            if media_type == "photo":
                sent = await bot.send_photo(chat_id=chat_id, photo=source, **kwargs)
            else:
                sent = await bot.send_animation(chat_id=chat_id, animation=source, **kwargs)

        uploaded_file_id = _message_file_id(sent, media_type)
        if uploaded_file_id:
            _remember_file_id(cache_key, media_type, uploaded_file_id)
        return sent


async def edit_message_with_local_media(
    message,
    path: str,
    media_type: str = "photo",
    caption: str | None = None,
    parse_mode=None,
    reply_markup=None,
):
    """Edit a message with a local photo/GIF and cache its Telegram file_id."""
    if media_type not in ("photo", "animation"):
        raise ValueError("media_type must be 'photo' or 'animation'")

    cache_key = _asset_cache_key(path, media_type)
    async with _lock_for(cache_key):
        file_id = get_telegram_media_file_id(cache_key, media_type)

        async def _edit(media):
            input_media = (
                InputMediaPhoto(media=media, caption=caption, parse_mode=parse_mode)
                if media_type == "photo"
                else InputMediaAnimation(media=media, caption=caption, parse_mode=parse_mode)
            )
            return await message.edit_media(media=input_media, reply_markup=reply_markup)

        if file_id:
            try:
                return await _edit(file_id)
            except BadRequest as exc:
                if not _is_invalid_cached_file_id(exc):
                    raise
                delete_telegram_media_file_id(cache_key)
                print("[MEDIA CACHE] Telegram rechazó un file_id; se volverá a subir el recurso.")

        with open(path, "rb") as source:
            edited = await _edit(source)

        uploaded_file_id = _message_file_id(edited, media_type)
        if uploaded_file_id:
            save_telegram_media_file_id(cache_key, media_type, uploaded_file_id)
        return edited
