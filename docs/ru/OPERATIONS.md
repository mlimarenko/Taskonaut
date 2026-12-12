# Эксплуатация установки

[Документация](README.md) · [Быстрый старт](QUICKSTART.md) · [Архитектура](ARCHITECTURE.md)

Taskonaut хранит состояние. PostgreSQL хранит разговоры, гранты, receipts и
installation state; object storage - неизменяемые артефакты; Temporal - durable
исполнение; runners дают изолированные компьютеры.

## Роли

| Роль | Ответственность |
| --- | --- |
| `api` | HTTP, сессии, файлы, настройки и веб-интерфейс |
| `coordinator` | Dispatch, reconciliation и владение workflow |
| `broker` | Общее владение моделью, admission и accounting |
| `worker` | Исполнение агента, инструменты и вызовы коннекторов |
| `proxy` | Ingress, маршрутизация broker и readiness gate |
| `database` | PostgreSQL: продуктовая и native схемы |
| `object storage` | Приватные артефакты и неизменяемые доказательства |
| `Temporal` | Durable workflows и activities |
| `runner` | Изолированный shell/desktop workspace |

Standalone объединяет роли сервера. Split запускает `api`, `coordinator`,
`broker` и `worker` отдельно. Не смешивайте работающий split с standalone на одном
state.

## Health

В каталоге установки Docker выполните `sh taskonaut.sh status`. В режиме split
проверьте заголовки ответа `/health` каждой роли: `X-Taskonaut-Role`,
`X-Taskonaut-Build`, `X-Taskonaut-Core` и `X-Taskonaut-Owner`. По одному телу
ответа в JSON нельзя определить сборку.

```sh
docker compose ps -a
docker compose logs setup
docker compose logs --tail=100
```

В standalone проверьте журнал `app`. В split отдельно проверьте `api`,
`coordinator`, `worker` и `broker`.

Kubernetes:

```sh
kubectl -n taskonaut get pods
kubectl -n taskonaut rollout status deploy/api-server
kubectl -n taskonaut rollout status deploy/worker-server
```

После Argo CD sync проверьте rollout и идентичности pod. `Synced` с падающим pod -
не успех. Публичный `/broker/health` должен вернуть broker, а не API.

## Установка

Следуйте [руководству по установке Docker](../../server/deploy/docker/README.md).
В standalone можно запустить PostgreSQL и хранилище объектов вместе с приложением.
Для split нужны внешние сервисы, а до активации нужно
[опубликовать процесс по умолчанию](../../server/deploy/docker/README.md#first-split-startup).
В обоих режимах можно использовать встроенный Temporal. Проверка готовности
не подтверждает, что модель отвечает.

## Обновление

Используйте [команду обновления пакета](../../server/deploy/docker/README.md#planned-package-upgrades).
Не меняйте схемы вручную и не запускайте новый образ через `docker compose up`.

Для базы с нативной схемой v2 нужен [переход с остановкой приложения](../../server/docs/schema-migrations.md#offline-upgrade-from-native-v2).
Процедура с `--verify-only` ниже не меняет схему.

Если результат внешней операции или запроса к модели неизвестен, дождитесь
статуса `drained`, не останавливая текущие роли. Не сбрасывайте схемы и не
меняйте ключ шифрования.

Для Kubernetes и Argo CD используйте раздел «Server update without a schema
migration» в руководстве по развертыванию Taskonaut в репозитории инфраструктуры.
После `begin-upgrade` подтвердите остановку всех четырех ролей, выполните
`apply-upgrade --verify-only` из нового образа и примените только проверенные
Deployments и измененные ConfigMaps. Затем завершите обновление и возобновите
работу. Не запускайте синхронизацию или `prune` для всего приложения Argo CD
или отложенных Jobs.

Проверки после применения выбранных ресурсов:

```sh
kubectl -n taskonaut rollout status deploy/api-server
kubectl -n taskonaut rollout status deploy/worker-server
```

Сверьте образ и ревизию установки, проверьте состояние ролей и выполните
реальный запрос. Одного статуса `Synced` недостаточно.

## Runners

У слота runner свои хранилище, идентификатор и квитанция подготовки. Один слот
принадлежит одной сессии. Перед первым запуском [подготовьте слот в Compose](../../server/deploy/docker/README.md#one-shell-slot-on-compose).
Команда `prepare-runner` принимает сначала **число байтов на том**, затем
**число inode на том**.

Для обновления образа нужна соответствующая квитанция подготовки. `Invalid
physical inventory` или `Preparation receipt mismatch` означают, что слот не
подходит образу. Подготовьте новый слот или оставьте проверенный образ:
при очистке слота можно потерять рабочие данные.

## Backup и restore

Backup PostgreSQL и object storage как одну recovery point. История, гранты,
acceptance records и installation state ссылаются на object ids.

- PostgreSQL: согласованный backup product и native схем.
- Object storage: versioned private bucket, installation prefix и encryption key.
- Installation state: сохраняйте `installation.json`; не перегенерируйте, пока
  database volume существует.
- Проверьте restore на отдельной установке.

## Maintenance и recovery

Pause, drain, finalize и resume - отдельные операции. Используйте документированную
процедуру, когда deployment должен перестать обслуживать:

- [Maintenance activation](../../server/docs/maintenance-activation.md)
- [Role quiescence](../../server/docs/role-quiescence.md)
- [Workspace recovery](../../server/docs/pydantic-workspace-recovery.md)
- [Worker checkpoint handoff](../../server/docs/worker-checkpoint-handoff.md)
- [History handoff](../../server/docs/pydantic-history-handoff.md)

Сохраненные ответы и отложенные вопросы записываются до settlement workspace.
Файловая система runner - не backup; загрузки хранятся отдельно. Переподключенный
разговор может предупредить, что старый компьютер недоступен.

## Наблюдаемость

- Чат показывает шаги и визиты. Раскройте прошлый turn или **Детали шага**.
- **Debug trace** экспортирует активность сессии для медленного или упавшего turn.
- [Turn timing](../../server/docs/turn-timing.md) объясняет время turn;
  [debug traces](../../server/docs/debug-traces.md) описывает экспорт.
- Структурированные логи экспортируются по OTLP/HTTP. Задайте
  `OTEL_LOGS_EXPORTER=otlp` и либо `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT` (точный URL
  `/v1/logs`), либо базовый `OTEL_EXPORTER_OTLP_ENDPOINT`; внешний origin - HTTPS.
  `OTEL_RESOURCE_ATTRIBUTES` добавляет `deployment.environment.name` и `host.name`.
- GlitchTip/Sentry включается явно: DSN-файл и HTTPS origin. Это не замена health
  ролей.
- **Настройки** показывают статус **Экспорта Lens** администраторам. `HTTP accepted`
  означает, что collector принял запрос, а не что данные проиндексированы или
  worker здоров.

## Безопасность

- Держите credentials провайдеров в secret store host, не в чате и репозитории.
- Для людей используйте OIDC/OAuth, для машинной работы - отдельные подключения.
- Держите write-гранты узкими. Отзывайте подключение вместо правки истории.
- Сохраняйте `installation.json`, encryption key и object prefix как одну единицу.
- Изменение публичного маршрута - изменение безопасности: проверьте
  `/broker/health` и readiness-маркер ingress.

## Связанные страницы

- [Подключения](CONNECTORS.md)
- [Reviewed delivery](DELIVERY.md)
- [Архитектура](ARCHITECTURE.md)
- [Глубокий технический справочник](../../server/docs/README.md)
