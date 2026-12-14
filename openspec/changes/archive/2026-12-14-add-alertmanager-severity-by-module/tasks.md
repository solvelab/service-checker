# Tasks

## 1. Implementação
- [x] 1.1 Ler e validar `ALERTMANAGER_SEVERITY_BY_MODULE` em `app/core/config.py`, com aviso por par ignorado.
- [x] 1.2 Usar a severidade do módulo em `AlertmanagerNotifier._build_alert`, só para incidente de serviço.

## 2. Documentação
- [x] 2.1 README do canal (variável, tabela de labels, transição e silences), `DOCKER.md`, `.env.example` e `deployment.example.yaml`.

## 3. Testes
- [x] 3.1 Incidente, recuperação, módulo fora da lista, sem a variável e falha de monitoramento.
- [x] 3.2 Leitura da variável: válida, malformada, severidade inválida, módulo desconhecido, maiúsculas e espaços.
- [x] 3.3 Evidência real: simulação contra um Alertmanager com rota para `severity="critical"`.
- [x] 3.4 bug-hunter no diff.

## 4. Validação
- [x] 4.1 `ruff check app tests scripts` e `pytest tests/` verdes.
- [x] 4.2 `openspec validate add-alertmanager-severity-by-module --strict`.
- [x] 4.3 Em produção, o pod sobe na versão nova sem re-alerta. Evidência: v2.21.0 em 2026-12-14, pod Running/Ready, 15 alertas pendentes restaurados sem descarte, 0 alertas reenviados e 0 linhas ERROR após a subida.
