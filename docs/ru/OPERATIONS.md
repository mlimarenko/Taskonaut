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

Проверяйте `/health`, а не только статус контейнера. Здоровая роль сообщает core,
role, build и owner identity.

```sh
docker compose ps -a
docker compose logs setup
docker compose logs --tail=100 api coordinator worker broker
```

Kubernetes:

```sh
kubectl -n taskonaut get pods
kubectl -n taskonaut rollout status deploy/api-server
kubectl -n taskonaut rollout status deploy/worker-server
```

После Argo CD sync проверьте rollout и идентичности pod. `Synced` с падающим pod -
не успех. Публичный `/broker/health` должен вернуть broker, а не API.

## Установка

Каноническая процедура:
[server/deploy/docker/README.md](../../server/deploy/docker/README.md).

```sh
cd server/deploy/docker
cp .env.example .env
# Задайте database, object storage, Temporal, inference и runner.
sh taskonaut.sh up
```

Split:

```sh
TASKONAUT_INSTALL_TOPOLOGY=split sh taskonaut.sh up
```

Helper ждет health сервисов и activation job. Он не доказывает работу модели.
Свежая v1 установка стартует с отдельных схем и приватного bucket; данные старого
продукта не переносятся.

## Обновление

Используйте upgrade helper, а не ручную правку схем или `docker compose up` на
измененном образе. Образ содержит revision источника.

```sh
sh upgrade.sh <registry>/taskonaut-server:<version> \
  sha256:<release-manifest-digest> \
  <full-source-sha>
```

Helper:

1. проверяет tag, digest и revision образа;
2. дренирует текущие роли;
3. готовит схемы и native state кандидатом;
4. обновляет `TASKONAUT_IMAGE` после подготовки;
5. запускает роли, проверяет health и открывает ingress;
6. возобновляет исполнение.

Pending effect или неизвестный inference receipt могут не дать `drained`;
оставьте текущие роли запущенными. Не сбрасывайте схемы, не перегенерируйте ключ
шифрования и не обходите неизвестный внешний эффект.

Kubernetes и Argo CD:

```sh
# Обновите image pin в infrastructure repo, затем sync.
argocd app get taskonaut
argocd app sync taskonaut --assumeYes
kubectl -n taskonaut rollout status deploy/api-server
```

Проверьте образ, revision установки, health ролей и реальный запрос. `Synced` сам
по себе не доказательство.

## Runners

Слот runner имеет свое storage, identity и preparation receipt. Один слот
принадлежит одной сессии. Подготовьте Docker storage перед первым запуском:

```sh
cd server/deploy/docker
sh taskonaut.sh prepare-runner <backing-space-mb> <image-space-mb>
```

Обновление образа требует совпадающего preparation receipt. `Invalid physical
inventory` или `Preparation receipt mismatch` означают несовпадение слота и
образа. Перейдите на свежий слот или оставьте known-good образ; очистка слота
может уничтожить данные workspace.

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
- **Настройки** показывают статус **Экспорта Lens**. `HTTP accepted` означает, что
  collector принял запрос, а не что данные проиндексированы или worker здоров.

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
