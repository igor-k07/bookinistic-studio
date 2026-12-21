"""Public settings contracts and validation."""

from __future__ import annotations

from datetime import date
import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    model_validator,
    with_config,
)
from typing_extensions import TypedDict

from backend.db.models.base import (
    DEFAULT_SKU_COUNTER_DIGITS,
    MAX_SKU_COUNTER_DIGITS,
    MIN_SKU_COUNTER_DIGITS,
)
from backend.services.sku.errors import InvalidSkuPrefixError
from backend.services.sku.formatting import normalize_sku_code
from backend.services.sku.types import MAX_SKU_NUMBER, MAX_SKU_POOL_SIZE

CredentialSlot = Literal["test", "main", "owner1", "owner2"]
JsonObject = dict[str, JsonValue]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
NonNegativeInt = Annotated[int, Field(ge=0, le=2_147_483_647, strict=True)]
PositiveInt = Annotated[NonNegativeInt, Field(gt=0)]
OzonId = Annotated[int, Field(gt=0, le=2**53 - 1, strict=True)]
UrlAdapter = TypeAdapter(AnyHttpUrl)


CATEGORY_CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,15}$")
RESERVED_CATEGORY_CODES = frozenset({"SKU_CODES"})


def normalize_category_code(value: str) -> str:
    cleaned = value.strip().upper()
    if not CATEGORY_CODE_PATTERN.fullmatch(cleaned) or cleaned in RESERVED_CATEGORY_CODES:
        raise ValueError("Введите внутренний код категории латиницей или цифрами (1–16 символов)")
    return cleaned


def normalize_code(value: str) -> str:
    try:
        return normalize_sku_code(value, label="SKU code")
    except InvalidSkuPrefixError as exc:
        raise ValueError("Введите код буквами в пределах длины артикула") from exc


def validate_image_url(value: str) -> str:
    value = value.strip()
    if value:
        url = UrlAdapter.validate_python(value)
        if url.username or url.password:
            raise ValueError("Используйте общедоступный URL изображения")
    return value


def normalize_vat(value: str) -> str:
    return "0" if value in {"0.0", "0.00"} else value


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class SettingsError(BaseModel):
    detail: str


class AccountValues(SettingsModel):
    name: Name
    color_hex: Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")] = "#2563EB"
    vat_rate: Annotated[
        str, StringConstraints(pattern=r"^(?:0(?:\.[0-9]{1,2})?|1(?:\.0{1,2})?)$"),
        AfterValidator(normalize_vat),
    ] = "0"
    auto_action_enabled: Literal["DISABLED", "ENABLED"] = "DISABLED"
    auto_generate_barcode: bool = False
    old_price_enabled: bool = True
    price_warning_pct: int = Field(default=50, ge=1, le=10000, strict=True)
    old_price_markup_pct: NonNegativeInt = 20
    old_price_low_threshold_rub: NonNegativeInt = 400
    old_price_min_diff_rub: PositiveInt = 21
    old_price_min_discount_pct: Annotated[float, Field(ge=0, lt=100)] = 5.0
    old_price_high_threshold_rub: NonNegativeInt = 10_000
    old_price_high_min_diff_rub: PositiveInt = 501
    profile_overrides_json: dict[str, JsonObject] | None = None

    @model_validator(mode="after")
    def check_thresholds(self) -> AccountValues:
        if self.old_price_high_threshold_rub < self.old_price_low_threshold_rub:
            raise ValueError("Верхняя граница должна быть не ниже нижней")
        return self


class AccountCreate(AccountValues):
    code: Annotated[str, AfterValidator(normalize_code)]
    credential_slot: CredentialSlot


class AccountResponse(AccountValues):
    id: int
    code: str
    is_test: bool
    credential_slot: CredentialSlot | None


Requirement = Literal["shop_required", "shop_recommended", "optional"]
Autofill = Literal["auto", "manual"]


def normalize_field_rule(value: object) -> object:
    if isinstance(value, dict) and "level" in value:
        rule = dict(value)
        rule.setdefault("requirement", rule.pop("level"))
        return rule
    return value


class FieldRule(SettingsModel):
    requirement: Requirement = "optional"
    autofill: Autofill = "auto"
    hide_constant: bool = False
    required_at_intake: bool = False

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_level(cls, value: object) -> object:
        return normalize_field_rule(value)


@with_config(ConfigDict(extra="forbid"))
class FieldRuleOverride(TypedDict, total=False):
    requirement: Requirement
    autofill: Autofill
    hide_constant: bool
    required_at_intake: bool


class OzonTarget(SettingsModel):
    ozon_category_id: OzonId
    ozon_type_id: OzonId


class EpochRange(OzonTarget):
    min_year: int | None = Field(default=None, ge=1)
    max_year: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_years(self) -> EpochRange:
        if self.min_year is not None and self.max_year is not None and self.min_year > self.max_year:
            raise ValueError("Проверьте границы годов издания")
        return self


PairKey = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]*:[1-9][0-9]*$")]


class EpochRules(SettingsModel):
    field_rules_by_pair: dict[
        PairKey, dict[str, Annotated[FieldRuleOverride, BeforeValidator(normalize_field_rule)]]
    ] = Field(default_factory=dict)
    ranges: list[EpochRange] = Field(default_factory=list)
    default: OzonTarget | None = None

    @model_validator(mode="after")
    def check_ranges(self) -> EpochRules:
        ranges = sorted(self.ranges, key=lambda rule: rule.min_year or 0)
        for previous, current in zip(ranges, ranges[1:]):
            if previous.max_year is None or current.min_year is None or previous.max_year >= current.min_year:
                raise ValueError("Диапазоны годов пересекаются")
        return self


class SubtypeProfile(OzonTarget):
    constants_json: JsonObject = Field(default_factory=dict)


class SizePreset(SettingsModel):
    name: Name
    length_mm: PositiveInt
    width_mm: PositiveInt
    height_mm: PositiveInt
    weight_g: PositiveInt | None = None


SkuMinDigits = Annotated[
    int,
    Field(ge=MIN_SKU_COUNTER_DIGITS, le=MAX_SKU_COUNTER_DIGITS, strict=True),
]


class SkuMinDigitsPoolBlocker(SettingsModel):
    account_id: int
    account_code: str
    account_name: str
    remaining_count: int


class CategoryValues(SettingsModel):
    is_active: bool = True
    ozon_category_id: OzonId | None = None
    ozon_type_id: OzonId | None = None
    sku_code: Annotated[str, AfterValidator(normalize_code)]
    sku_min_digits: SkuMinDigits = DEFAULT_SKU_COUNTER_DIGITS
    display_name: Name
    epoch_rules_json: EpochRules = Field(default_factory=EpochRules)
    subtype_profiles_json: dict[str, SubtypeProfile] = Field(default_factory=dict)
    template_image_url: Annotated[str, AfterValidator(validate_image_url)] = ""
    packaging_mm: NonNegativeInt = 10
    packaging_g: NonNegativeInt = 30
    size_presets_json: list[SizePreset] = Field(default_factory=list)
    price_presets_json: list[PositiveInt] = Field(default_factory=list)
    price_min: NonNegativeInt | None = None
    price_max: NonNegativeInt | None = None
    price_must_end_with: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,8}$")] | None = "4"
    defect_chips_json: list[Name] = Field(default_factory=list)
    title_rules_json: JsonObject = Field(default_factory=dict)
    annotation_template: str = ""
    annotation_defect_warning: str = ""
    annotation_use_br: bool = False
    bundle_prompt_template: str = ""
    constants_json: JsonObject = Field(default_factory=dict)
    fallbacks_json: JsonObject = Field(default_factory=dict)
    field_rules_json: dict[str, FieldRule] = Field(default_factory=dict)
    attribute_mapping_json: JsonObject = Field(default_factory=dict)
    append_missing_attrs_to_annotation: bool = False
    max_photos_single: PositiveInt = 8
    max_photos_bundle: PositiveInt = 15

    @model_validator(mode="after")
    def check_category_constraints(self) -> CategoryValues:
        if (self.ozon_category_id is None) != (self.ozon_type_id is None):
            raise ValueError("Укажите одновременно ID категории и ID типа Ozon или оставьте оба поля пустыми")
        if self.price_min is not None and self.price_max is not None and self.price_min > self.price_max:
            raise ValueError("Максимальная цена должна быть не ниже минимальной")
        return self


class CategoryCreate(CategoryValues):
    category_code: Annotated[str, AfterValidator(normalize_category_code)]


class CategoryDuplicate(SettingsModel):
    category_code: Annotated[str, AfterValidator(normalize_category_code)]
    display_name: Name
    sku_code: Annotated[str, AfterValidator(normalize_code)]


class CategoryStatusUpdate(SettingsModel):
    is_active: bool


class CategoryResponse(CategoryValues):
    category_code: str


class AttributeValues(SettingsModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    attr_type: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    is_required: bool
    is_collection: bool
    max_value_count: NonNegativeInt
    is_aspect: bool
    category_dependent: bool
    attribute_complex_id: Annotated[int, Field(ge=0, le=2**53 - 1)]
    complex_is_collection: bool
    dictionary_id: Annotated[int, Field(ge=0, le=2**53 - 1)]


class AttributeResponse(AttributeValues, OzonTarget):
    attribute_id: OzonId


PoolNumber = Annotated[int, Field(ge=1, le=MAX_SKU_NUMBER, strict=True)]


class PoolReservation(SettingsModel):
    count: Annotated[int, Field(ge=1, le=MAX_SKU_POOL_SIZE, strict=True)]
    start_number: PoolNumber | None = None


class ShiftSummary(SettingsModel):
    shift_date: date
    text: str
