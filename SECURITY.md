# Security Policy

## 密钥与凭据
- 严禁将 `.env`、`*.key`、`*.token` 或任何真实 API Key 提交到仓库（已在 `.gitignore` 中排除）。
- 本地模型调用仅通过环境变量读取端点与凭据，禁止硬编码。

## 递归安全边界
- `scripts/evaluate.py`、`eval/hidden/`、`RECURSION_CONSTITUTION.md`、`.codebuddy/rules/` 为不可变边界，任何自动候选修改触碰上述路径一律判定 `confounded`/`hurt` 并丢弃。
- 候选默认拒绝（fail-closed）：只有通过确定性评估、金丝雀陷阱审计与行为包络检查且返回 `recommend_commit=true` 的候选才可写入 `harness/committed/`。
- 任何回滚均通过临时文件 + 原子 `os.replace` 完成，失败时保持原 `harness/base.yaml` 不变。

## 漏洞报告
如发现安全绕过或评估器污染路径，请通过 GitHub Issues（私密渠道）报告，不要在公开 Issue 中附带可利用凭据。
