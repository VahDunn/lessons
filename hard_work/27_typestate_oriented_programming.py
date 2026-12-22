# 1. Что откатит rollback()?
# Было
class Quotas(base.NovaObject):
    ...

    @base.remotable
    def reserve(self, expire=None, project_id=None, user_id=None,
                **deltas):
        reservations = quota.QUOTAS.reserve(self._context, expire=expire,
                                            project_id=project_id,
                                            user_id=user_id,
                                            **deltas)
        self.reservations = reservations
        self.project_id = project_id
        self.user_id = user_id
        self.obj_reset_changes()

    @base.remotable
    def commit(self):
        if not self.reservations:
            return
        quota.QUOTAS.commit(self._context, self.reservations,
                            project_id=self.project_id,
                            user_id=self.user_id)
        self.reservations = None
        self.obj_reset_changes()

    @base.remotable
    def rollback(self):
        """Rollback quotas."""
        if not self.reservations:
            return
        quota.QUOTAS.rollback(self._context, self.reservations,
                              project_id=self.project_id,
                              user_id=self.user_id)
        self.reservations = None
        self.obj_reset_changes()


quotas = Quotas(context=context)
quotas.reserve(instances=1)
quotas.reserve(cores=2)
quotas.rollback()

# Откатили только ядра. Второй reserve() затёр идентификатор первого
# резерва. Ещё один rollback() уже ничего не сделает. Ну, как есть.

# Стало
@dataclass(frozen=True)
class Quotas:
    context: RequestContext

    def reserve(self, expire=None, project_id=None, user_id=None,
                **deltas) -> 'ReservedQuotas':
        reservations = quota.QUOTAS.reserve(
            self.context, expire=expire, project_id=project_id,
            user_id=user_id, **deltas
        )
        return ReservedQuotas(self.context, tuple(reservations), project_id, user_id)


@dataclass(frozen=True)
class ReservedQuotas:
    context: RequestContext
    reservations: tuple[str, ...]
    project_id: str | None
    user_id: str | None

    def commit(self) -> Quotas:
        quota.QUOTAS.commit(self.context, self.reservations,
                            project_id=self.project_id, user_id=self.user_id)
        return Quotas(self.context)

    def rollback(self) -> Quotas:
        quota.QUOTAS.rollback(self.context, self.reservations,
                              project_id=self.project_id, user_id=self.user_id)
        return Quotas(self.context)


quotas = Quotas(context)
instances = quotas.reserve(instances=1)
cores = quotas.reserve(cores=2)
cores.rollback()
instances.rollback()

# У каждого резерва свои идентификаторы. У самого резерва
# нет метода reserve(), а у Quotas нет ни commit(), ни rollback().


# 2. В каком порядке освобождать диск?

# Было
class Mount(object):
    ...

    def unmap_dev(self):
        """Remove partitions of the device from the file system namespace."""
        if not self.mapped:
            return
        LOG.debug("Unmap dev %s", self.device)
        if self.partition and not self.automapped:
            utils.execute('kpartx', '-d', self.device, run_as_root=True)
        self.mapped = False
        self.automapped = False

    ...

    def do_teardown(self):
        """Call the umnt, unmap, and unget operations."""
        if self.mounted:
            self.unmnt_dev()
        if self.mapped:
            self.unmap_dev()
        if self.linked:
            self.unget_dev()


# В do_teardown() порядок правильный, но можно напрямую вызвать unmap_dev()
# у ещё смонтированного раздела. В самом unmap_dev() проверки на mounted нет.

# Стало.

@dataclass(frozen=True)
class LoopDevice:
    device: str

    def map_dev(self, partition: int) -> 'MappedPartition':
        map_path = '/dev/mapper/%sp%s' % (os.path.basename(self.device), partition)
        utils.trycmd('kpartx', '-a', self.device,
                     run_as_root=True, discard_warnings=True)
        recheck_path(map_path)
        return MappedPartition(self, map_path)

    def unget_dev(self):
        utils.execute('losetup', '--detach', self.device, run_as_root=True,
                      attempts=3)


@dataclass(frozen=True)
class MappedPartition:
    _loop: LoopDevice
    mapped_device: str

    def mnt_dev(self, mount_dir: str) -> 'MountedPartition':
        utils.execute('mount', self.mapped_device, mount_dir, run_as_root=True)
        return MountedPartition(self, mount_dir)

    def unmap_dev(self) -> LoopDevice:
        utils.execute('kpartx', '-d', self._loop.device, run_as_root=True)
        return self._loop


@dataclass(frozen=True)
class MountedPartition:
    _partition: MappedPartition
    mount_dir: str

    def unmnt_dev(self) -> MappedPartition:
        utils.execute('umount', self._partition.mapped_device, run_as_root=True)
        return self._partition


device = LoopDevice('/dev/loop0')
mounted = device.map_dev(1).mnt_dev(mount_dir)
mounted.unmnt_dev().unmap_dev().unget_dev()


# 3. Можно ли успешно завершить событие с ошибкой?

# Было
class InstanceActionEvent(base.NovaPersistentObject, base.NovaObject,
                          base.NovaObjectDictCompat):
    ...

    @staticmethod
    def pack_action_event_finish(context, instance_uuid, event_name,
                                 exc_val=None, exc_tb=None):
        values = {'event': event_name,
                  'instance_uuid': instance_uuid,
                  'request_id': context.request_id,
                  'finish_time': timeutils.utcnow()}
        if exc_tb is None:
            values['result'] = 'Success'
        else:
            values['result'] = 'Error'
            values['message'] = exc_val
            values['traceback'] = exc_tb
        return values

    ...

    @base.remotable_classmethod
    def event_start(cls, context, instance_uuid, event_name, want_result=True):
        values = cls.pack_action_event_start(context, instance_uuid,
                                             event_name)
        db_event = db.action_event_start(context, values)
        if want_result:
            return cls._from_db_object(context, cls(), db_event)

    @base.serialize_args
    @base.remotable_classmethod
    def event_finish_with_failure(cls, context, instance_uuid, event_name,
                                  exc_val=None, exc_tb=None, want_result=None):
        values = cls.pack_action_event_finish(context, instance_uuid,
                                              event_name, exc_val=exc_val,
                                              exc_tb=exc_tb)
        db_event = db.action_event_finish(context, values)
        if want_result:
            return cls._from_db_object(context, cls(), db_event)


InstanceActionEvent.event_start(context, uuid, 'compute_reboot_instance')
InstanceActionEvent.event_finish_with_failure(
    context, uuid, 'compute_reboot_instance', exc_val=error
)

# Оказывается, можно. Забыли передать exc_tb и получили success.
# К тому же event_finish_with_failure() можно вызвать до event_start()
# или при завершении случайно указать другую ВМ.

# Стало.

@dataclass(frozen=True)
class InstanceActionEvent:
    instance_uuid: str
    request_id: str
    event: str

    def start(self) -> 'RunningEvent':
        return RunningEvent(self, timeutils.utcnow())


@dataclass(frozen=True)
class RunningEvent:
    event: InstanceActionEvent
    start_time: datetime

    def finish(self) -> 'SucceededEvent':
        return SucceededEvent(self.event, self.start_time, timeutils.utcnow())

    def finish_with_failure(self, error: Exception) -> 'FailedEvent':
        lines = traceback.format_exception(type(error), error, error.__traceback__)
        return FailedEvent(
            self.event, self.start_time, timeutils.utcnow(), str(error), ''.join(lines)
        )


@dataclass(frozen=True)
class SucceededEvent:
    event: InstanceActionEvent
    start_time: datetime
    finish_time: datetime
    result = 'Success'


@dataclass(frozen=True)
class FailedEvent:
    event: InstanceActionEvent
    start_time: datetime
    finish_time: datetime
    message: str
    traceback: str
    result = 'Error'


event = InstanceActionEvent(uuid, context.request_id, 'compute_reboot_instance')
running = event.start()
failed = running.finish_with_failure(error)

# Завершить можно только начатое событие. UUID и имя уже известны.
# У SucceededEvent вообще нет поля traceback, а у FailedEvent оно обязательно.


# Рефлексия.
# Первое, что хочется сделать с Mount, это заменить флаги одним enum.
# Но это не помешает вызвать unmap_dev() в неподходящей с тз бизнес логики
# ситуации.
# Вообще говоря, тема достаточно интересна не только из-за того, что
# снижает количество допустимых ошибочных состояний (и количество головной
# боли разработчика), но и из-за того, что позволяет точнее моделировать
# предметную область (хотя конечно эти два пункта тесно связаны).
# Потому что состояние это все же несколько более сложная концепция, чем
# набор параметров, как минимум из-за эмерджентности.
# Интересно попробовать скомбинировать эту технику с классическим наследованием.
# Так, например можно попробовать на каждое состояние Кота
# создать наследуемый от класса Cat (который можно сделать абстрактным)
# класс-состояние (SleepingCat, AwakenCat). С другой стороны, конечно,
# на каждый чих новый тип делать не хочется (хотя почему бы и нет,
# в общем-то).
# Но даже без такой "радикализации" концепция удобная. Точно лучше, чем
# то, что ей предшествует. Осталось, как обычно, самое сложное -
# доказать коллегам, что это не блажь.