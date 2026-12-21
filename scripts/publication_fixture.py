"""Offline publication exercise, installed only in the freshly reset UI sandbox."""

import json
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import select

from backend.db.models import BookDetails, CategoryProfile, Item, OzonAccount, OzonListing, SkuCounter
from backend.db.session import create_db_engine, create_session_factory
from backend.services.dictionaries import resolve_item
from backend.services.ozon_client import OzonClient, OzonError
from backend.services.ozon_sync.dictionaries import write_dictionary
from backend.services.ozon_sync.types import DictionaryValue
from backend.config import get_settings

SAMPLES = Path(__file__).resolve().parents[1] / "docs" / "ozon-samples"


def sample(filename: str):
    return json.loads((SAMPLES / filename).read_text(encoding="utf-8"))


class OfflineOzon:
    def __init__(self, archived: dict):
        self.products = {archived["id"]: archived}
        self.tasks = {}
        self.delay_once = set()

    async def product_info(self, *, product_ids=(), offer_ids=()):
        return [row.copy() for key, row in self.products.items()
                if key in product_ids or row["offer_id"] in offer_ids]

    async def unarchive_product(self, product_id):
        self.products[product_id]["is_archived"] = False
        return {"result": True}

    async def submit_product(self, product):
        task = 100 + len(self.tasks)
        offer = product["offer_id"]
        match = await self.product_info(offer_ids=[offer])
        pid = match[0]["id"] if match else 1000 + task
        errors = []
        if "Ручной опрос" in product["name"]:
            self.delay_once.add(task)
        if "Устаревшая категория" in product["name"]:
            errors = [{"code": "category_obsolete"}]
        elif "Ошибка" in product["name"]:
            errors = [{"code": "attribute_invalid", "attribute_id": 4184}]
        else:
            self.products[pid] = {
                "id": pid, "offer_id": offer, "is_archived": False, "price": product["price"],
                "old_price": product.get("old_price", ""), "statuses": {"status_failed": ""},
                "primary_image": [], "images": [], "availabilities": [{"reasons": [{"id": 17}]}],
            }
        self.tasks[task] = {"product_id": pid, "offer_id": offer,
                            "status": "failed" if errors else "imported", "errors": errors}
        return {"result": {"task_id": task}}

    async def import_status(self, task_id):
        if task_id in self.delay_once:
            self.delay_once.remove(task_id)
            raise OzonError("На стенде потерян первый ответ по задаче.")
        return {"result": {"items": [self.tasks[task_id]]}}

    async def rename_product(self, old, new):
        product, = await self.product_info(offer_ids=[old])
        self.products[product["id"]]["offer_id"] = new
        return {"errors": []}

    async def search_dictionary(self, *args):
        return []

    async def dictionary_pages(self, *args):
        yield []

    def __getattr__(self, name):
        raise OzonError("Метод недоступен на изолированном стенде")


async def install(url: str):
    settings = get_settings()
    if settings.database_url != url or settings.ozon_test_api_key or settings.ozon_test_client_id:
        raise RuntimeError("Expected the isolated database and disabled test credentials")
    archive = sample("05b_old_price_over_400_and_external_img.json")["tsbk99003r_settled_snapshot"]
    archive.update(is_archived=True, primary_image=[], images=[], price="154")
    ozon = OfflineOzon(archive)

    @asynccontextmanager
    async def client(account, settings):
        if not account.is_test or account.code != "TS":
            raise OzonError("Доступен только TS")
        yield ozon

    OzonClient.for_account = staticmethod(client)
    engine = create_db_engine(url)
    factory = create_session_factory(engine)
    probe = sample("04_permissions_and_restore.json")["step_4_1_create"]["request_payload"]["items"][0]
    pair = probe["description_category_id"], probe["type_id"]
    values = {row["id"]: row["values"][0] for row in probe["attributes"]}
    values[8229] = {"value": "Печатная книга", "dictionary_value_id": pair[1]}
    cards = []
    async with factory.begin() as session:
        account = (await session.scalars(select(OzonAccount))).one()
        assert account.is_test and account.code == "TS"
        profile = await session.get(CategoryProfile, "BK")
        profile.template_image_url = probe["images"][0]
        profile.annotation_template = "{annotation_plot}\n\nСостояние: {defects}"
        profile.constants_json = {str(key): values[key] for key in (85, 22232, 23273)}
        await write_dictionary(session, {
            (*pair, aid, entry["dictionary_value_id"]): DictionaryValue(entry["value"], False, True)
            for aid, entry in values.items() if entry.get("dictionary_value_id")
        })
        session.add(SkuCounter(account_id=account.id, category_code="BK", pool_start=99010, pool_end=99099,
                               last_number=99009))
        for index, title in enumerate(("Архивный сборник", "Северные повести", "Рассказы о море", "Ошибка ISBN")):
            archived = index == 0
            listing = OzonListing(account_id=account.id, ozon_status="archived" if archived else "draft",
                                  ozon_product_id=archive["id"] if archived else None,
                                  offer_id=archive["offer_id"] if archived else None,
                                  ozon_category_id=pair[0], ozon_type_id=pair[1],
                                  last_error_json={"observed_price": "154"} if archived else None)
            item = Item(title=title, base_title=title, price=504, length_mm=215, width_mm=145,
                        height_mm=25, weight_g=350, dimensions_include_packaging=archived,
                        workflow_status="archived" if archived else "review", listings=[listing],
                        search_text=title.lower(), book_details=BookDetails(year=1984, authors_json=[values[105]["value"]]),
                        annotation_final="Сборник рассказов. Старый подвал." if archived else "Сборник рассказов.",
                        field_meta_json={"annotation_plot": {"legacy_ozon_annotation": True}} if archived else {})
            cards.append(item)
            session.add(item)
    for item in cards:
        await resolve_item(factory, settings, item.id, account.id)
    await engine.dispose()
