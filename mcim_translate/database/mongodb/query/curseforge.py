from typing import List, Optional, Iterable
import time

from mcim_translate.translate import Translation
from mcim_translate.constants import Platform
from mcim_translate.database.mongodb import database
from mcim_translate.config import Config
from mcim_translate.logger import log

config = Config.load()

translate_config = config.translate


def query_curseforge_database(
    batch_size: int, exclude_ids: Optional[Iterable] = None
) -> List[Translation]:
    start_time = time.time()

    results: List[Translation] = []

    translated_curseforge_collection = database.get_collection("curseforge_translated")

    query: dict = {"need_to_update": True}
    if exclude_ids:
        query["_id"] = {"$nin": list(exclude_ids)}

    for translated_mod in translated_curseforge_collection.find(
        query, {"_id": 1, "original": 1}
    ).limit(batch_size):
        results.append(
            Translation(
                platform=Platform.CURSEFORGE,
                id=translated_mod["_id"],
                original_text=translated_mod.get("original") or "",
                translated_text=None,
            )
        )

    log.debug(
        f"Found {len(results)} Curseforge records in {round(time.time() - start_time, 2)} seconds."
    )

    return results

def get_estimate_curseforge_translation_count() -> int:
    translated_curseforge_collection = database.get_collection("curseforge_translated")
    return translated_curseforge_collection.count_documents({"need_to_update": True})