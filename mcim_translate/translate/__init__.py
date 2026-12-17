from openai import OpenAI
from pydantic import BaseModel
from typing import List, Union, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import json
import re
import time

from mcim_translate.logger import log
from mcim_translate.config import Config
from mcim_translate.constants import Platform, Mode
from mcim_translate.database.mongodb import database

translate_config = Config.load().translate

CLIENT = OpenAI(api_key=translate_config.api_key, base_url=translate_config.base_url)
if translate_config.enable_backup:
    BACKUP_CLIENT = OpenAI(
        api_key=translate_config.backup_api_key,
        base_url=translate_config.backup_base_url,
    )
else:
    BACKUP_CLIENT = None

CHUNK_SIZE = translate_config.chunk_size
BATCH_SIZE = max(1, translate_config.batch_size)


class Translation(BaseModel):
    platform: Platform
    id: Union[int, str]
    original_text: str
    translated_text: Optional[str] = None
    mode: Mode = Mode.UPGRADE


def post_processing_text(translated_text: str) -> str:
    """
    后处理译文

    - 去掉首尾空格
    - 去掉首尾 \n
    - 为中英文之间添加空格
    - 替换关键字
    """
    if not translated_text:
        return ""

    translated_text = translated_text.strip()
    translated_text = translated_text.strip("\n")

    # 替换特定关键字
    tables = {
        "我的世界": "Minecraft",
    }
    for key, value in tables.items():
        translated_text = translated_text.replace(key, value)

    # 为中英文词语之间添加空格
    translated_text = re.sub(
        r"([a-zA-Z0-9])([\u4e00-\u9fa5])", r"\1 \2", translated_text
    )
    translated_text = re.sub(
        r"([\u4e00-\u9fa5])([a-zA-Z0-9])", r"\1 \2", translated_text
    )

    # 添加更多替换规则
    return translated_text


def _build_single_system_prompt(target_language: str) -> str:
    return (
        f"Translate the introduction text of a Minecraft Mod into {target_language}. "
        "Do not translate mod-specific terms. "
        f"Translate vanilla Minecraft item names according to the {target_language} Minecraft Wiki. "
        "No explanations, no additional notes, only the translated text."
    )


def _build_batch_system_prompt(target_language: str) -> str:
    return (
        f"Translate each Minecraft Mod introduction in the input JSON object into {target_language}. "
        "Preserve mod names, loader names, and mod-specific proper nouns. "
        f"Translate vanilla Minecraft items, blocks, mobs, and biomes according to the official {target_language} Minecraft Wiki. "
        f"Keep text already in {target_language} natural. "
        "Return ONLY a compact JSON object with the exact same keys as the input, without explanations."
    )


def _create_completion(
    messages: list[dict],
    mode: Mode = Mode.UPGRADE,
    json_mode: bool = False,
    timeout: int = 60,
):
    if mode == Mode.DOWNGRADE:
        if not BACKUP_CLIENT:
            log.warning("Backup client is not available.")
            return None
        kwargs = {
            "model": translate_config.backup_model,
            "messages": messages,
            "temperature": translate_config.temperature,
            "timeout": timeout,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        return BACKUP_CLIENT.chat.completions.create(**kwargs)

    thinking_enabled = (
        isinstance(translate_config.extra_body, dict)
        and isinstance(translate_config.extra_body.get("thinking"), dict)
        and translate_config.extra_body["thinking"].get("type") == "enabled"
    )
    kwargs = {
        "model": translate_config.model,
        "messages": messages,
        "temperature": translate_config.temperature,
        "timeout": timeout,
    }
    if thinking_enabled and translate_config.reasoning_effort is not None:
        kwargs["reasoning_effort"] = translate_config.reasoning_effort
    if translate_config.extra_body is not None:
        kwargs["extra_body"] = translate_config.extra_body
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    return CLIENT.chat.completions.create(**kwargs)


def _extract_usage_tokens(response) -> tuple[int, int, int, int]:
    usage = getattr(response, "usage", None)
    if not usage:
        return 0, 0, 0, 0
    total_tokens = getattr(usage, "total_tokens", 0) or 0
    prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
    completion_tokens = getattr(usage, "completion_tokens", 0) or 0
    cached_tokens = getattr(usage, "prompt_cache_hit_tokens", None)
    if cached_tokens is None:
        details = getattr(usage, "prompt_tokens_details", None)
        cached_tokens = getattr(details, "cached_tokens", 0) if details else 0
    return total_tokens, prompt_tokens, cached_tokens or 0, completion_tokens


def _parse_batch_json(raw_content: Optional[str]) -> Optional[dict]:
    if not raw_content:
        return None
    cleaned = raw_content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as e:
        log.warning(f"Failed to parse batch JSON response: {e}")
        return None
    if not isinstance(parsed, dict):
        log.warning("Batch response JSON is not an object.")
        return None
    return parsed


def translate_text(
    text: str,
    target_language: str = translate_config.target_language,
    mode: Mode = Mode.UPGRADE,
) -> tuple[Optional[str], int]:
    try:
        message = [
            {
                "role": "system",
                "content": _build_single_system_prompt(target_language),
            },
            {"role": "user", "content": text},
        ]
        response = _create_completion(message, mode=mode, json_mode=False, timeout=60)
        if not response:
            raise Exception("Failed to get response from API")

        translated_text = response.choices[0].message.content
        total_tokens, _, _, _ = _extract_usage_tokens(response)
        translated_text = post_processing_text(translated_text)
        if not translated_text:
            return None, total_tokens
        return translated_text, total_tokens
    except Exception as e:
        log.error(e)
        return None, 0


def translate_texts_batch(
    texts: List[str],
    target_language: str = translate_config.target_language,
    mode: Mode = Mode.UPGRADE,
) -> tuple[dict[int, str], int]:
    if not texts:
        return {}, 0

    payload = {str(i): text for i, text in enumerate(texts)}
    try:
        message = [
            {
                "role": "system",
                "content": _build_batch_system_prompt(target_language),
            },
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]
        response = _create_completion(message, mode=mode, json_mode=True, timeout=120)
        if not response:
            raise Exception("Failed to get response from API")

        raw_content = response.choices[0].message.content
        total_tokens, prompt_tokens, cached_tokens, completion_tokens = (
            _extract_usage_tokens(response)
        )
        log.debug(
            f"Batch API usage ({len(texts)} items): prompt={prompt_tokens} (cached={cached_tokens}), "
            f"completion={completion_tokens}, total={total_tokens}"
        )

        parsed = _parse_batch_json(raw_content)
        if parsed is None:
            return {}, total_tokens

        results: dict[int, str] = {}
        for i in range(len(texts)):
            val = parsed.get(str(i))
            if isinstance(val, str):
                processed = post_processing_text(val)
                if processed:
                    results[i] = processed
        return results, total_tokens
    except Exception as e:
        log.error(f"Batch translation failed ({len(texts)} items): {e}")
        return {}, 0


def process_translation(
    translation: Translation, mode: Mode
) -> tuple[Optional[Translation], int]:
    if not translation.original_text or not translation.original_text.strip():
        translation.translated_text = ""
        return translation, 0

    start_time = time.time()
    log.debug(f"Translating {translation.model_dump()}...")
    translated_text, total_tokens = translate_text(translation.original_text, mode=mode)
    if translated_text:
        translation.translated_text = translated_text
        log.debug(
            f"Translated {translation.model_dump()} with {total_tokens} tokens in {round(time.time() - start_time, 2)} seconds."
        )
        return translation, total_tokens
    else:
        log.error(
            f"Failed to translate {translation.model_dump()} in {round(time.time() - start_time, 2)} seconds."
        )
        return None, total_tokens


def _process_single_with_backup(
    translation: Translation,
) -> tuple[Optional[Translation], int]:
    result, tokens = process_translation(translation, Mode.UPGRADE)
    total_tokens = tokens
    if result is not None:
        return result, total_tokens

    if translate_config.enable_backup and BACKUP_CLIENT:
        backup_result, backup_tokens = process_translation(translation, Mode.DOWNGRADE)
        total_tokens += backup_tokens
        if backup_result is not None:
            return backup_result, total_tokens

    return None, total_tokens


def process_batch_translations(
    translations: List[Translation],
    mode: Mode = Mode.UPGRADE,
) -> tuple[List[Translation], List[Translation], int]:
    if not translations:
        return [], [], 0

    success_jobs: List[Translation] = []
    failed_jobs: List[Translation] = []
    pending: List[Translation] = []
    total_tokens = 0

    for item in translations:
        if not item.original_text or not item.original_text.strip():
            item.translated_text = ""
            success_jobs.append(item)
        else:
            pending.append(item)

    if not pending:
        return success_jobs, failed_jobs, total_tokens

    if len(pending) == 1 or translate_config.batch_size <= 1:
        for item in pending:
            result, tokens = _process_single_with_backup(item)
            total_tokens += tokens
            if result is not None:
                success_jobs.append(result)
            else:
                failed_jobs.append(item)
        return success_jobs, failed_jobs, total_tokens

    start_time = time.time()
    translated_map, batch_tokens = translate_texts_batch(
        [item.original_text for item in pending],
        mode=mode,
    )
    total_tokens += batch_tokens

    missing: List[Translation] = []
    for i, item in enumerate(pending):
        translated_text = translated_map.get(i)
        if translated_text:
            item.translated_text = translated_text
            success_jobs.append(item)
        else:
            missing.append(item)

    log.info(
        f"Batch translated {len(pending) - len(missing)}/{len(pending)} items "
        f"with {batch_tokens} tokens in {round(time.time() - start_time, 2)}s."
    )

    if missing:
        log.warning(
            f"{len(missing)}/{len(pending)} items missing/failed in batch, falling back to single translation."
        )
        for item in missing:
            result, tokens = _process_single_with_backup(item)
            total_tokens += tokens
            if result is not None:
                success_jobs.append(result)
            else:
                failed_jobs.append(item)

    return success_jobs, failed_jobs, total_tokens


def _split_batches(
    translations: List[Translation], batch_size: int
) -> List[List[Translation]]:
    size = max(1, batch_size)
    return [translations[i : i + size] for i in range(0, len(translations), size)]


def process_multi_translations(
    translations: List[Translation],
) -> tuple[List[Translation], List[Translation], int]:
    if not translations:
        return [], [], 0

    batches = _split_batches(translations, translate_config.batch_size)
    success_jobs: List[Translation] = []
    failed_jobs: List[Translation] = []
    total_used_token = 0

    if translate_config.multiprocess and len(batches) > 1:
        max_workers = max(1, min(translate_config.max_workers, len(batches)))
        log.info(
            f"Translating {len(translations)} texts in {len(batches)} batches "
            f"(batch_size={translate_config.batch_size}, max_workers={max_workers})..."
        )
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(process_batch_translations, batch, Mode.UPGRADE): batch
                for batch in batches
            }
            for future in as_completed(futures):
                batch = futures[future]
                try:
                    batch_success, batch_failed, tokens = future.result()
                    success_jobs.extend(batch_success)
                    failed_jobs.extend(batch_failed)
                    total_used_token += tokens
                except Exception as e:
                    log.error(f"Error processing batch of {len(batch)} items: {e}")
                    failed_jobs.extend(batch)
    else:
        log.info(
            f"Translating {len(translations)} texts in {len(batches)} batches "
            f"(batch_size={translate_config.batch_size})..."
        )
        for batch in batches:
            batch_success, batch_failed, tokens = process_batch_translations(
                batch, Mode.UPGRADE
            )
            success_jobs.extend(batch_success)
            failed_jobs.extend(batch_failed)
            total_used_token += tokens

    log.info(
        f"Translated {len(success_jobs)}/{len(translations)} texts, failed {len(failed_jobs)}."
    )
    return success_jobs, failed_jobs, total_used_token


def update_translation(translation: Translation):
    if translation.platform == Platform.MODRINTH:
        collection = database.get_collection("modrinth_translated")
    else:
        collection = database.get_collection("curseforge_translated")
    collection.update_one(
        {"_id": translation.id},
        {
            "$set": {
                "translated": translation.translated_text,
                "original": translation.original_text,
                "translated_at": datetime.now(),
                "need_to_update": False,
                # "translated_model":
            }
        },
        upsert=True,
    )
