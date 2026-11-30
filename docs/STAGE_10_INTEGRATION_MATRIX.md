# Матрица интеграции 10.48

Доказательства относятся к синтетическим данным, локальному IPC и временным БД SQLite v7. Именованный канал Windows проверяется под имеющимся тестовым SID. Во всех строках независимая приёмка под четырьмя SID остаётся обязательной. Дополнительные условия указаны в последнем столбце.

| ID | Сценарий | Файл и тест | Уровень | Результат | Ограничение и условие приёмки |
| --- | --- | --- | --- | --- | --- |
| R01 | Бесплатный Responses и SSE | test_controller_executor_integration.py, test_responses_free_execution_uses_registered_adapter_over_windows_pipe, test_responses_sse_uses_protected_free_cycle | Интеграционный | PASS | Отдельный контроллер и именованный канал, синтетический провайдер. |
| R02 | Несколько кандидатов | test_task_handoff.py, test_ranking_is_deterministic_with_sufficient_observed_history | Интеграционный | PASS | Данные качества и скорости в тесте синтетические. |
| R03 | Исчерпание квоты | test_task_handoff.py, test_router_explains_exhausted_free_quota_without_paid_fallback | Интеграционный | PASS | Синтетический общий пул. |
| R04 | Временная недоступность | test_task_handoff.py, test_retry_after_temporarily_excludes_provider_from_router | Интеграционный | PASS | Истечение проверяется подменой часов. |
| R05 | Retry-After от транспорта | test_controller_executor_integration.py, test_scoped_transport_retry_after_persists_and_cannot_be_replayed | Интеграционный | PASS | IPC-кодеки вызываются в процессе теста, нужен отдельный SID. |
| R06 | Конкурентные агенты | test_controller_executor_integration.py, test_distinct_trusted_agents_compete_for_one_free_pool_slot; test_approval_gateway.py, test_shared_free_quota_is_atomic_and_unknown_usage_survives_restart | Интеграционный | PASS | Разные доверенные агенты, параллельные соединения SQLite в одном процессе. |
| R07 | Финансовые лимиты | test_approval_gateway.py, test_controller_limits_share_reservation_transaction, test_shared_agent_limit_and_release_are_atomic, test_provider_limit_wins_before_model_when_both_exceeded, test_parallel_approvals_cannot_overbook_budget | Интеграционный | PASS | Синтетическая политика и денежный резерв, проверка реального биллинга отдельно. |
| R08 | Смена тарифа | test_controller_executor_integration.py, test_stale_zero_tariff_quote_cannot_create_free_permit, test_free_scope_refuses_changed_tariff_before_claim | Интеграционный | PASS | Проверены интервалы до выдачи и перед отметкой отправки. |
| R09 | Смена финансовой политики | test_approval_gateway.py, test_policy_changes_are_refused_before_reservation_and_claim | Интеграционный | PASS | Новая политика загружается в контроллер теста. |
| R10 | Подмена агента, модели, запроса | test_approval_gateway.py, test_task_agent_is_persisted_and_public_arguments_cannot_override_it, test_lifecycle_and_exact_payload_binding; test_controller_executor_integration.py, test_04_modified_request, test_substituted_model_never_reserves_through_controller | Интеграционный | PASS | Подмена модели и байтов отклоняется до резерва. |
| R11 | Повтор разрешения | test_controller_executor_integration.py, test_windows_pipe_full_cycle_and_replay, test_responses_sse_uses_protected_free_cycle | Интеграционный | PASS | Тестовый канал и синтетическая отправка. |
| R12 | Повтор сверки | test_controller_executor_integration.py, test_metered_evidence_crosses_scoped_protocol_and_replay_is_idempotent, test_free_scope_binds_exact_request_and_preserves_uncertain_usage | Интеграционный | PASS | Синтетические сообщения и подтверждения. |
| R13 | Потеря IPC | test_controller_executor_integration.py, test_free_lost_claim_reply_never_runs_and_recovery_preserves_hold | Интеграционный | PASS | Искусственная потеря ответа после отметки. |
| R14 | Незавершённый SSE | test_controller_executor_integration.py, test_incomplete_responses_sse_holds_reserve_and_refuses_replay; test_provider_transport.py, test_responses_stream_accepts_only_complete_measured_event | Интеграционный и модульный | PASS | Синтетический исход и разбор протокола, обрыв реального канала отдельно. |
| R15 | Общий дедлайн | test_provider_transport.py, test_pinned_deadline_refuses_late_dns_before_connect, test_blocking_headers_are_interrupted_after_send; test_controller_executor_integration.py, test_sse_deadline_propagates_to_protected_quota_state | Интеграционный | PASS | Сокеты и часы синтетические, дедлайн доведён до состояния резерва. |
| R16 | Отмена до и после отправки | test_controller_executor_integration.py, test_free_cancel_before_claim_releases_quota, test_free_cancel_after_claim_holds_quota | Интеграционный | PASS | Разрешение streaming, подмена момента сигнала отмены. |
| R17 | Неопределённое списание | test_controller_executor_integration.py, test_07_unknown_cost_preserves_hold | Интеграционный | PASS | Реальная сверка отдельно. |
| R18 | Аварийная остановка | test_controller_executor_integration.py, test_08_emergency_stop | Интеграционный | PASS | Синтетическое исполнение. |
| R19 | Перезапуск контроллера | test_controller_executor_integration.py, test_controller_process_restart_recovers_claim_without_resending | Интеграционный | PASS | Отдельный процесс под тестовым SID. |
| R20 | Перезапуск исполнителя | test_controller_executor_integration.py, test_executor_process_death_recovers_claim_without_resending | Интеграционный | PASS | Проверено падение процесса и восстановление. |
| R21 | Смена периода | test_approval_gateway.py, test_uncertain_agent_hold_survives_restart_and_month_rollover, test_restart_and_moscow_day_boundary_preserve_outstanding_hold | Интеграционный | PASS | Синтетические часы. |
| R22 | Восстановление временной БД | test_controller_executor_integration.py, test_sqlite_snapshot_restores_unsettled_quota_and_one_shot_permit | Интеграционный | PASS | SQLite Backup API, рабочий откат отдельно. |
| R23 | Обход контроллера | test_controller_executor_integration.py, test_free_scope_binds_exact_request_and_preserves_uncertain_usage; test_controller_service.py, test_04_foreign_operation_is_refused_before_finance | Интеграционный и модульный | PASS | Прямые операции по привязанной квоте запрещены, отрицательная проверка ACL отдельно. |
| R24 | Неразрешённая оплата | test_controller_executor_integration.py, test_03_unapproved_request | Интеграционный | PASS | Реального платного запроса нет. |
| R25 | Модель отключена после выбора | test_controller_executor_integration.py, test_model_unavailable_after_route_never_reserves_quota | Интеграционный | PASS | Временная БД, до выдачи разрешения резерв не создаётся. |

При независимой приёмке проверить цепочку Deadline → IPC → состояние резерва при разрыве канала в изолированной Windows-ВМ. Производственный биллинг, Timeweb и рабочая миграция остаются отдельными условиями.

Полная регрессия: 739 тестов, 738 успешных, 0 ошибок, 1 прежний пропуск Windows symlink. Контроллер и исполнитель 42/42. Архив: backup_stage10_47_48_checkpoint_739_tests.zip.

Дополнение к R08/R09/R22/R23: test_controller_executor_integration.py содержит test_trusted_routing_history_restarts_binds_permit_and_omits_prompt и test_concurrent_routing_decision_replay_and_stale_tariff. Они проверяют SQLite v8, привязку, повтор, отсутствие записи пользовательского текста и отказ изменения снимка. Сценарии под отдельными SID ожидаются.
