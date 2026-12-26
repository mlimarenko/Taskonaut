<p align="center">
  <img src="../../server/native/web/assets/taskonaut-mark.svg" alt="Знак Taskonaut" width="72">
</p>

<h1 align="center">Документация Taskonaut</h1>
<p align="center">Самостоятельно размещаемое AI-рабочее место для кода и работы с подключенными сервисами.</p>

<p align="center">
  <a href="https://github.com/mlimarenko/taskonaut/releases"><img src="https://img.shields.io/github/v/release/mlimarenko/taskonaut?style=flat-square&amp;logo=github&amp;color=16855b" alt="Версия"></a>
  <a href="https://hub.docker.com/r/pipingspace/taskonaut-server"><img src="https://img.shields.io/docker/pulls/pipingspace/taskonaut-server?style=flat-square&amp;logo=docker&amp;logoColor=white&amp;color=2496ed" alt="Загрузки pipingspace/taskonaut-server"></a>
</p>

<p align="center">
  <a href="../en/README.md">English</a> · <b>Русский</b>
</p>

<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="../../server/docs/assets/native/home.png">
    <img src="../../server/docs/assets/native/home.gif" width="1180" alt="Переключение чатов, настройка списка сессий, добавление блока ожидания в граф проверки релиза и выбор подключения GitLab в Taskonaut.">
  </picture>
</p>

Taskonaut связывает модель с репозиториями, трекерами, чатами, поиском и
инфраструктурой через именованные подключения. Видимый процесс планирует
работу, Temporal ведет выполнение, изолированный runner дает компьютер.

Секреты не попадают в историю разговора. Внешние записи фиксируются;
неизвестная запись ждет сверки и не повторяется.

## С чего начать

| Задача | Документ |
| --- | --- |
| Установить Taskonaut и отправить первое сообщение | [QUICKSTART.md](QUICKSTART.md) |
| Сбросить забытый пароль администратора в standalone | [Восстановление доступа](../../server/deploy/docker/README.md#lost-standalone-administrator-password) |
| Подключить MCP-клиент к своей учетной записи | [Личный доступ по MCP](CONNECTORS.md#личный-доступ-по-mcp) |
| Изучить интерфейс и подготовить демонстрацию | [UI-TOUR.md](UI-TOUR.md) |
| Проверить расходы и разобраться в начислениях | [Настройки и отчеты](UI-TOUR.md#настройки-и-отчеты) |
| Подключить GitLab, SonarQube, Slack, YouTrack или другой сервис | [CONNECTORS.md](CONNECTORS.md) |
| Собрать поток: блоки, переходы и примеры | [FLOWS.md](FLOWS.md) |
| Развернуть, обновить, забрать резервную копию и восстановить | [OPERATIONS.md](OPERATIONS.md) |
| Понять reviewed delivery и приемку | [DELIVERY.md](DELIVERY.md) |
| Понять исполнение, роли и хранение | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Прочитать глубокий технический справочник | [server/docs/README.md](../../server/docs/README.md) |

## Что такое Taskonaut

- **Видимый процесс.** Каждый запуск - граф шагов. Чат обновляет текущий шаг на
  месте; прошлые шаги сохраняют вызовы инструментов и результат.
- **Устойчивый turn.** Исполнением владеет Temporal. Запуск переживает
  перезапуск, медленный провайдер и закрытие браузера.
- **Изолированное рабочее место.** Runner дает агенту shell, файлы и, при
  необходимости, рабочий стол. Файлы и история сохраняются после освобождения
  компьютера.
- **Явная модель доступа.** У одного провайдера может быть несколько именованных
  аккаунтов. У каждого подключения своя область, read-only, согласие на запись и
  исключения инструментов.
- **Ворота доставки.** Независимый ревьюер проверяет точный head merge request.
  Host сливает только проверенный head или ждет решения владельца.

## Структура репозитория

| Путь | Содержимое |
| --- | --- |
| `server/native/` | Нативный runtime, API, worker, workflows и веб-интерфейс |
| `server/app/` | Сервисы коннекторов, адаптеры провайдеров и продуктовое хранение |
| `server/deploy/docker/` | Docker-установка и helper обновления |
| `server/docs/` | Глубокий справочник по runtime, доставке, хранению и восстановлению |
| `images/` | Определения образов server и runner |
| `docs/en/`, `docs/ru/` | Продуктовые и эксплуатационные руководства на двух языках |

## Язык и границы

Английское и русское руководства описывают один продукт. Код, ключи
конфигурации, имена протоколов и команд остаются дословными. Глубокий
справочник в `server/docs/` владеет контрактами runtime, receipt схем,
maintenance и recovery.
