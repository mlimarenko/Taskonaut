# Архитектура

[Документация](README.md) · [Эксплуатация](OPERATIONS.md) · [Глубокий справочник](../../server/docs/architecture.md)

Taskonaut добавляет identity, authorization, admission, presentation, accounting и
storage policy вокруг Pydantic AI и Harness. Temporal владеет durable исполнением.
LiteLLM дает model routes. Runners дают изолированные компьютеры.

```mermaid
flowchart LR
  Client[Веб-чат или проверенный канал] --> API[API: авторизация и сохранение ввода]
  API --> DB[(PostgreSQL)]
  Coordinator[Coordinator: dispatch и reconcile] --> DB
  Coordinator --> Temporal[Temporal workflows]
  Temporal --> Worker[Worker: Pydantic AI и Harness]
  Worker --> Model[LiteLLM Responses и Decisions]
  Worker --> Runner[Изолированный runner и компьютер]
  Worker --> Services[Авторизованные сервисы]
  Worker --> DB
  Worker --> Objects[(Приватный object storage)]
  Broker[Broker: общее владение и accounting] --> DB
  DB --> API
```

## Turn

1. API проверяет caller, видимость разговора и выбранные гранты, затем записывает
   ввод с deduplication identity.
2. Coordinator запускает или сигналит Temporal workflow разговора. Активное
   исполнение возобновляет только Temporal.
3. Workflow ведет агента через SDK iterator. Harness дает planning, skills,
   compaction, questions и delegation.
4. Каждая activity заново проверяет authority. Кэш схемы инструмента не дает
   разрешения. Неизвестная внешняя запись сохраняет durable receipt и не
   повторяется.
5. Принятые ответы и отложенные вопросы сохраняются до settlement workspace.
   Сохраненные загрузки отделены от файловой системы runner.

## Роли

| Граница | Владелец |
| --- | --- |
| Разговор, ответ, вопрос | API и database |
| Dispatch и recovery | Coordinator |
| Workflow и activity history | Temporal |
| Шаги агента, tools и model calls | Worker |
| Общее владение моделью и стоимость | Broker |
| Изолированный shell/desktop | Runner |
| Неизменяемые evidence и artifacts | Object storage |
| Credentials | Host services, не модель |

Standalone объединяет роли сервера. Split держит их раздельно, но использует общие
PostgreSQL, object storage и Temporal. Один образ может запускать любую роль; роль
и конфигурация решают, что ей можно.

## Авторизация

- Подключение - именованный грант, не аккаунт провайдера.
- Account, project, repository, library или namespace scope сужают видимость.
- Read-only не открывает запись. Write-грант все равно требует операции в конечном
  каталоге и, где нужно, явного эффекта.
- Промпт, навык или подтверждение не возвращают отозванный грант.
- Аргументы провайдера проверяются по live definition. Измененная схема или
  удаленный инструмент fail closed.

## Модели и стоимость

LiteLLM routes несут два протокола:

- **Responses** для ходов агента.
- **Decisions** для структурированных вердиктов, например reviewed delivery.

Route объявляет роли, transport и, для Decisions, проверенную границу. Broker
владеет общим admission и accounting в split. Host резервирует стоимость
inference, записывает receipt и восстанавливает прерванный запрос. Упавший вызов
модели не повторяется как успешный.

## Хранение

- PostgreSQL хранит состояние приложения в отдельных схемах. При запуске каждая
  серверная роль проверяет [квитанции схем](../../server/docs/schema-migrations.md).
- Object storage хранит неизменяемые артефакты и evidence под installation prefix.
  Он приватный и зашифрованный; ключ принадлежит установке.
- `installation.json` хранит source revision, schema receipts и installation
  identity. Не перегенерируйте его, пока data volume существует.
- Файлы workspace отделены от истории разговора. Освобожденный runner не
  становится backup.

## Runners

Слот runner имеет свой storage, identity и preparation receipt. Receipt связывает
слот с точным runner image и physical inventory. Повторное использование runner с
другим образом требует совпадающего слота; иначе он вернет `Invalid physical
inventory` или `Preparation receipt mismatch`. Это safety check.

Runners бывают Docker-контейнерами, Kubernetes workloads или retained Lambda
computers. Продукт хранит scoped workspace identity сессии и предупреждает, когда
старый компьютер недоступен.

## Дальше

- [Архитектура и исполнение](../../server/docs/architecture.md)
- [Pydantic deployment contract](../../server/docs/pydantic-deployment.md)
- [PostgreSQL runtime](../../server/docs/postgres-runtime.md)
- [Object storage](../../server/docs/object-storage.md)
- [Reviewed delivery](../../server/docs/reviewed-delivery.md)
- [Подключения](../../server/docs/connection-catalog.md)
