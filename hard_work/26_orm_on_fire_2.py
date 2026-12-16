# Здесь не только и не столько про именно ОРМ, сколько про
# использование кода фреймворков в целом.

# 2.1. Сколько запросов выполнит один db.execute()?
#
#
result = await db.execute(select(User).where(User.id == user_id))
user = result.scalar_one_or_none()
#
# Казалось бы - один SELECT. А нет, два. Причем второй ради
# исключительно id, т.к. на связи в модели стояло lazy="selectin".
# Причем, я сравнивал разные lazy-истории, и эта одна из самых эффективных.
# Правда, по меркам ORM.
#
# 2.2.
#
# В запросе на создание флейвора в Compute API указано "swap": 0.

response = client.post(
    "/v2.1/flavors",
    headers=headers,
    json={"flavor": {**flavor_data, "swap": 0}},
)
flavor = response.json()["flavor"]
# Поймал там случайно принтом пустую строку.

# Открыл функциональный тест на создание и увидел там "swap": "".
# Полез смотреть, как формируется ответ в FlavorDetailResponse.from_domain().
#
"""
return cls(
    swap=flavor.swap or ""
)
"""
#
# Это конечно не совсем "подкапотный" код, но все же.
# Более того, это явный контракт, который мы (пока что)
# вынуждены соблюдать для обратной совместимости с другой версией API.


# 2.3. BaseComputeModel.extract_attrs().
#
# Тут как раз прочитал докстринг.
# "Взять атрибуты из произвольного объекта, игнорируя отсутствующие".
# Рассчитывал, что если из двух полей модели у объекта есть только id,
# то и получу словарь с одним id. На втором поле получил AttributeError.

from dataclasses import dataclass
from types import SimpleNamespace

from compute_api.common.base_model import BaseComputeModel


@dataclass
class FlavorInfo(BaseComputeModel):
    id: int
    name: str


row = SimpleNamespace(id=42)
FlavorInfo.extract_attrs(row)  # AttributeError: 'types.SimpleNamespace' object has no attribute 'name'

# Так вот. По умолчанию ignore_missing=(), и это дефолтное значение для
# набора атрибутов, которые надо проигнорировать :)
# Чтобы пропустить отсутствующее поле, его нужно явно передать.

attrs = FlavorInfo.extract_attrs(row, ignore_missing=("name",))
assert attrs == {"id": 42}


# 3.1. С работы
#
# Из БД приезжает JSON-массив имён хостов (JSON_ARRAYAGG).
# Для пары (aggregate_id, host) в БД есть констрейнт на уникальность.

# Было
def cast_hosts_before(hosts: str | None) -> list[str]:
    return [] if hosts is None else json.loads(hosts)


# Стало
def cast_hosts(hosts: str | None) -> set[str]:
    return set() if hosts is None else set(json.loads(hosts))


# Собственно, сужение типа и более жесткая гарантия. Реальный кейс,
# меня в ответ на него спросили "а какая разница, если ты все равно будешь множество
# проверять на непустое". После некоторого количества дискуссий таки убедил
# руководителя в том, что так можно и даже (в данном случае) чище
# (контракт сузился, проверки ушли, остальное осталось нетронутым)

# 3.2. Nova. Зоны доступности.
#
# У get_availability_zones() есть два флага.

# Было
def get_availability_zones_before(context, hostapi, get_only_available=False):
    disabled, enabled = hostapi.get_all_az(context)
    available = {az for zones in enabled.values() for az in zones}
    if get_only_available:
        return sorted(available)

    unavailable = {az for zones in disabled.values() for az in zones} - available
    return sorted(available), sorted(unavailable)


# Стало
class AvailabilityZones(object):
    def __init__(self, enabled, disabled):
        available = {az for zones in enabled.values() for az in zones}
        unavailable = {az for zones in disabled.values() for az in zones} - available
        self.available = sorted(available)
        self.unavailable = sorted(unavailable)


def get_availability_zones(context, hostapi):
    disabled, enabled = hostapi.get_all_az(context)
    return AvailabilityZones(enabled=enabled, disabled=disabled)


def requested_zones(context, hostapi, zip_test):
    zones = get_availability_zones(context, hostapi)
    if zip_test:
        return zones.available + zones.unavailable
    return zones.available


# Теперь распаковать результат get_availability_zones() в две переменные
# не получится. Плюс, исчезла зависимость от того, в каком порядке
# возвращаются группы. В get_all_az() первыми идут отключённые хосты,
# а в get_availability_zones() первыми шли доступные зоны.


# 3.3. Удалось ли обновить PDF?
#
# Сервис взаимодействия с pdf/xml файлами, с некоторой частью бизнес логики
# (подписания и все что с ними связано)

# Получение неподписанного отчета (если он есть на диске)

# Было
async def get_unsigned_report_before(report, storage):
    error = await update_pdf_document(report, storage)
    if error:
        return {"error": error}
    pages = await count_pages_and_create_pictures_if_required(storage)
    return {"status": "success", **create_return_dictionary(storage, pages)}


# По дороге до обработчика к словарю добавляется xml_hash,
# а process_get_request() заворачивает всё это в список.
# В контроллере статус ответа определяется вот так.
def response_status_before(res):
    return 500 if res[0].get("errors") else 200




# Тут много всего, можно исправить например вот так

# Стало
@dataclass(frozen=True)
class PdfReady:
    storage: "ReportStorageDescriptor"
    pages: int


class PdfUpdateError(Exception):
    pass


async def get_unsigned_report(report, storage) -> PdfReady:
    error = await update_pdf_document(report, storage)
    if error:
        raise PdfUpdateError(error)
    pages = await count_pages_and_create_pictures_if_required(storage)
    return PdfReady(storage, pages)


async def document_response(report, storage):
    result = await get_unsigned_report(report, storage)
    data = create_return_dictionary(result.storage, result.pages)
    data.update(status="success", xml_hash=None)
    return web.json_response([data], dumps=json_encoder.encode)


# Если get_unsigned_report() вернула управление без исключения, будет PdfReady.
# PdfUpdateError перехватывает общий обработчик исключений и возвращает HTTP 500.


# Рефлексия.
# Ну, в общем-то приятных сюрпризов мало. Особенно это касается "общепринятых"
# ОРМ. Не зря, не зря все алхимики на Core переходят! :)
# Хотел привести несколько примеров с прошлой работы, там прямо таки ортодоксы
# сидели в плане ОРМ, но не осталось дампа проекта. Впрочем, и без него
# примеров хватает. Причем, дело даже не только в самих ОРМ, сколько в
# логике "если активно используется, значит хорошее".
# В кодинге это, как мне кажется, обусловлено спецификой работы.
# В смысле, когда ты не видишь весь инструмент перед глазами сразу, а
# вынужден его очень аккуратно и медленно вырисовывать по размазанному по
# n (5+) слоям коду, это, разумеется, демотивирует от каких-либо
# изучений. А "неудобно этим работать" зачастую воспринимается
# (и активно насаждается некоторыми коллегами) как "это я просто плохо умею".
# Зачастую последнее, конечно, правда, но как будто реже, чем говорят.

