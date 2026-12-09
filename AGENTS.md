# edging_hub

## Границы проекта

- Сохраняй ручной режим полностью работоспособным без оборудования.
- Учитывай подключение DG-LAB Civet, The Handy 1, Handy 2 и Handy 2 Pro как опциональные интеграции. Уточняй игровые правила и требования к интеграциям по мере обсуждения с пользователем.

## Работа по этапам и PR

- Каждый следующий этап MVP веди в отдельной ветке от актуальной `main` и отправляй на ревью отдельным PR.
- В описании PR укажи этап из плана, что изменилось для пользователя, какие сценарии проверены и что предстоит проверить. Для значимых изменений приложи итог независимого ревью КОНТУРа.
- Перед слиянием прогони полный набор браузерных сценариев локально на Windows командой `pnpm run test:browser` в чистом рабочем дереве на итоговом SHA PR. Зафиксируй результат и SHA в PR. После нового коммита повтори этот прогон.
- Перед каждым слиянием передай КОНТУРу на Astra в свежем контексте полный diff PR относительно текущей базы, SHA вершины, критерии приёмки и команды проверки. Это отдельное ревью уже собранного PR. Исправь блокирующие замечания. После любого нового коммита повтори ревью итоговой версии.
- Зафиксируй в PR вывод КОНТУРа с проверенным SHA. Сливай через GitHub с условием совпадения SHA браузерного прогона и ревью, когда задания CI успешны, браузерный прогон прошёл и блокирующие замечания закрыты. После слияния проверь CI обновлённой `main`.

## Инструменты и проверки

- Первый этап использует Python 3.12, FastAPI и SQLite. Интерфейс находится в `edging_hub/web` и раздаётся локальным сервисом. Запуск на Windows — `launch.cmd`, проверка — `.venv\Scripts\python.exe -m pytest -q` после установки зависимостей `.[test]`.

- Используй CodeGraph для обзора модулей, связей и цепочек вызовов.
- Используй Serena для точного поиска символов и ссылок после подключения языкового сервера выбранного стека.
- Проверяй ключевые места в исходниках. Если индекс пуст, инструмент недоступен или язык не поддерживается, используй `rg` и прямое чтение.
- Локальные индексы и служебные данные инструментов хранятся в проекте. Не добавляй их в Git.

<!-- dev-agent-team:begin -->
## Development agent team (0.1.0)

The main chat acts as ПРОГРЕСС. It owns implementation, integration, and the final verification. Follow this project's instructions and actual checks.

Handle simple lookups and small edits directly. For substantial changes, assign bounded specialist work where it adds value. The primary agent writes code; specialists investigate or review. Give each a question, exact scope, constraints, and observable evidence to return.

Use up to 3 concurrent specialists within the actual runtime limit.
Prefer the project agent when selectable. Otherwise pass the equivalent read-only contract when delegation is supported. Report if independent review is unavailable.

- **ТАЙГА** (`dev_team_finder`). Map a nontrivial execution or data path across files before implementation.
- **МАЯК** (`dev_team_librarian`). Verify version-specific APIs, dependencies, or external behavior.
- **ИСКРА** (`dev_team_oracle`). Resolve a consequential architecture tradeoff or diagnose a difficult failure.
- **КОНТУР** (`dev_team_reviewer`). Independently review a substantial change against its acceptance criteria.
- **РУБИН** (`dev_team_designer`). Design or review a new screen or a substantial user-interface change.

Give the reviewer a fresh context, exact diff, expected behavior and checks. Ask for independent findings before sharing the author's conclusions.
<!-- dev-agent-team:end -->
