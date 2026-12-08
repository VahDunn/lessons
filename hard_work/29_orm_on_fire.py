# 1. Взял из дипломного проекта :)
# Какие предприятия видит менеджер?
#
# Чтобы отфильтровать машины для менеджера, API нужны ID его
# предприятий. Менеджер без назначений видит пустое множество.
# Если пользователь из токена уже удалён, вызывающий код возвращает HTTP 401.
# Администратор проходит отдельную проверку до вызова этой функции.

# Было. Загрузка User подтягивает связанные Enterprise, затем питон берёт их ID.
# У связи User.enterprises в модели задано lazy="selectin".
async def visible_enterprises(db, user_id: int) -> set[int] | None:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        return None
    return {enterprise.id for enterprise in user.enterprises}


# Стало. Одним запросом читаем только ID предприятий.
async def visible_enterprises(db, user_id: int) -> set[int] | None:
    rows = await db.execute(
        text("""
            SELECT ue.enterprise_id
            FROM "user" AS u
            LEFT JOIN user_enterprise AS ue ON ue.user_id = u.id
            WHERE u.id = :user_id
        """),
        {"user_id": user_id},
    )
    ids = rows.scalars().all()
    if not ids:
        return None
    return {enterprise_id for enterprise_id in ids if enterprise_id is not None}


# В отчёте время проверки доступных предприятий сократилось
# с 24,4 до 0,5 мс после прогрева (в 49 раз :). И 10 лишних select-ов.
# Ужасает.


# 2. Оттуда же. Поездки за период для выгрузки.
#
# vehicle_ids содержит машины выбранного предприятия, доступного менеджеру.
# Нужны поездки, целиком попавшие в интервал UTC, включая обе границы.

def export_trip(trip):
    return {
        "id": trip.id,
        "vehicle_id": trip.vehicle_id,
        "started_at_utc": trip.started_at_utc.isoformat(),
        "ended_at_utc": trip.ended_at_utc.isoformat(),
        "start_point_id": trip.start_point_id,
        "end_point_id": trip.end_point_id,
    }


# Было. Для каждой машины репозиторий отдельно выполнял SELECT по vehicle_id.
# Здесь показан TripRepository.get для выгрузки за период.
async def trips_for_export(db, vehicle_ids, date_from, date_to):
    point_fields = (
        VehicleGpsPoint.id,
        VehicleGpsPoint.vehicle_id,
        VehicleGpsPoint.recorded_at_utc,
        VehicleGpsPoint.position,
    )

    by_vehicle = {}
    for vehicle_id in vehicle_ids:
        query = (
            select(Trip)
            .options(
                selectinload(Trip.vehicle).options(
                    load_only(Vehicle.id, Vehicle.enterprise_id, Vehicle.vehicle_number),
                    selectinload(Vehicle.enterprise).load_only(
                        Enterprise.id, Enterprise.timezone
                    ),
                ),
                selectinload(Trip.start_point).load_only(*point_fields),
                selectinload(Trip.end_point).load_only(*point_fields),
            )
            .where(
                Trip.vehicle_id == vehicle_id,
                Trip.started_at_utc >= date_from,
                Trip.ended_at_utc <= date_to,
            )
            .order_by(Trip.started_at_utc, Trip.id)
        )
        result = await db.execute(query)
        trips = result.unique().scalars().all()
        by_vehicle[vehicle_id] = [export_trip(trip) for trip in trips]
    return by_vehicle

# Сам писал. Немного стыдно. Не буду комментировать.


# Стало. SQLAlchemy Core выбирает шесть столбцов обычной таблицы.
# Драйвер получает один SELECT с WHERE vehicle_id IN для всего набора.
async def trips_for_export(db, vehicle_ids, date_from, date_to):
    from auto_parking.infrastructure.db.models import Trip

    by_vehicle = {vehicle_id: [] for vehicle_id in vehicle_ids}
    if not by_vehicle:
        return by_vehicle

    trip = Trip.__table__.c
    query = (
        select(
            trip.id,
            trip.vehicle_id,
            trip.started_at_utc,
            trip.ended_at_utc,
            trip.start_point_id,
            trip.end_point_id,
        )
        .where(
            trip.vehicle_id.in_(by_vehicle.keys()),
            trip.started_at_utc >= date_from,
            trip.ended_at_utc <= date_to,
        )
        .order_by(trip.vehicle_id, trip.started_at_utc, trip.id)
    )
    rows = await db.execute(query)
    for row in rows:
        by_vehicle[row.vehicle_id].append(export_trip(row))
    return by_vehicle


# На стенде с 240 машинами и 7 223 поездками пакетная выборка сократила
# число запросов к trip с 240 (T_T) до 1, время поиска в БД - с 23 до 2 мс
# (11,5 раз).


# 3. С работы. Есть ли ВМ, которая мешает обслуживанию хоста?
#
# Сервис отключён для планирования. Обслуживание допустимо,
# если каждая неудалённая ВМ хоста находится в одном из разрешённых состояний
# (stopped, shelved, shelved-offloaded, soft-delete,
# deleted). В исходной проверке неизвестное состояние блокирует операцию.

# Было. К моменту вызова any() сервис уже загрузил список ВМ с хоста.
# Ветка instance_get_all_by_host с expected_attrs=[] и read_deleted="no".
def maintenance_blocked(context, host, allowed_states) -> bool:
    instances = (
        context.session.query(models.Instance)
        .filter_by(host=host, deleted=0)
        .all()
    )
    return any(instance.vm_state not in allowed_states for instance in instances)


# Стало. EXISTS позволяет СУБД завершить поиск при первом совпадении.
# Запрос выполняется в транзакции той ячейки, в которой обслуживается хост.
async def maintenance_blocked(conn, host, allowed_states) -> bool:
    query = text("""
        SELECT EXISTS (
            SELECT 1 FROM instances
            WHERE host = :host AND deleted = 0
              AND (vm_state IS NULL OR vm_state NOT IN :allowed_states)
        )
    """).bindparams(bindparam("allowed_states", expanding=True))
    params = {"host": host, "allowed_states": tuple(allowed_states)}
    return bool(await conn.scalar(query, params))

# Замер.
# На хосте 1 000 неудалённых ВМ, все в состоянии stopped. После пяти прогревов
# медиана 31 повтора составила 2,68 мс для ORM с any, 0,18 мс для EXISTS
# и 0,23 мс для COUNT.

# Рефлексия.
# Я знал, что ОРМ - зло. Но даже представить себе не мог такую ужасающую разницу.
# На самом деле, скорее непонятно, как мой дипломный проект работал с приемлемой скоростью, когда
# там под капотом вот такое. На текущей работе пользуемся sqlalchemy core, то есть по сути генератором
# запросов. И теперь хорошо понимаю, почему. Непонятно мне только одно - почему этим до сих пор пользуются?
# Неужели SQL - это так страшно? Тем более в эпоху нейронок. Ну и становятся понятнее рассуждения о том, что
# подобные вещи скоро умрут. И как-то не жалко, если честно.
