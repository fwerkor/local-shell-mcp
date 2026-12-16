<!-- i18n-source-sha256: 36379f6d3bebd7010032d4bb29f43dcb9e15dd68749e995d04fd418c6b07514d -->
# Tools reference

यह page वास्तविक MCP tool schemas से बनती है। Public tool surface बदलने के बाद English reference update करने के लिए `python scripts/generate-tools-reference.py` चलाएँ।

अधिकांश tools `ok`, `message` और `data` वाला structured `ToolResult` लौटाते हैं। `workspace_open` MCP App render करने के लिए model-visible state लौटाता है। अधिकतर execution/file tools optional `machine` लेते हैं; इसे छोड़ने पर controller workspace और देने पर connected worker उपयोग होता है। Git operations जानबूझकर dedicated Git wrappers की जगह `run_shell` या अन्य shell tool से की जाती हैं।

## Selection guide

| Need | Preferred tools |
|---|---|
| ChatGPT में execution monitor या collaborate करना | `workspace_open` |
| Environment inspect करना | `environment_get`, `file_tree`, `file_read` |
| Short command या Git operation चलाना | `run_shell` |
| Interactive या long task चलाना | `shell_start` or `job_start` |
| File में exact changes करना | `file_edit` or `file_patch` |
| File या directory transfer करना | `remote_transfer` |
| External MCP capability discover करना | `mcp_tool_search`, then `mcp_tool_inspect` |
| Page से interact करना | `browser_session`, `browser_snapshot`, then `browser_act` |
| Custom browser logic चलाना | `browser_run_script` |
| एक देशी डेस्कटॉप ऐप को नियंत्रित करें | `gui_list`, `gui_state`, then `gui_action` |
| Remote machine पर काम करना | उसी tool के साथ `machine` उपयोग करें; केवल worker administration के लिए `remote_*` |

## Interactive workspace

### `workspace_open`

स्पष्ट रूप से दिए गए Logical Session को दिखाने वाला Live Workspace खोलें या पुनः उपयोग करें। session_manage से मिला सक्रिय session_id दें। Workspace कभी भी MCP transport से task identity का अनुमान नहीं लगाता; जब कोई Logical Session सक्रिय न हो तो स्पष्ट रूप से null दें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `session_id` | `string \| null` | required |  |
| `machine` | `string \| null` | `null` |  |
| `cwd` | `string` | `"."` |  |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

## Environment, Skills और task state

### `environment_get`

Local या remote machine की version, workspace, auth, policy और environment information लौटाती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `skill_list`

Installed Agent Skills को instructions load किए बिना सूचीबद्ध करती है। MCP tool surface स्थिर रहता है; Skill directories जोड़ने/हटाने का प्रभाव अगली call में दिखता है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `skill_load`

`skill_list` से exact name द्वारा installed Skill load करती है। पूर्ण `SKILL.md` instructions और related file paths लौटाती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `name` | `string` | required |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `skill_read`

Installed Skill की एक related text file पढ़ती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `name` | `string` | required |  |
| `path` | `string` | required |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `secret_scan`

Commit या push से पहले local workspace text files में common secrets scan करती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `cwd` | `string` | `"."` |  |
| `glob` | `string \| null` | `null` |  |
| `max_results` | `integer` | `200` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `session_manage`

एक durable Logical Session को प्रबंधित करें। start नई task बनाता है और उसका session_id लौटाता है। resume केवल उसी explicit session_id को जारी रखता है जो user ने दिया हो या इस conversation में पहले से मौजूद हो। start के अलावा हर action में session_id आवश्यक है। Actions: start, resume, get, report, finish, cancel, delete. report summary/findings/next/blockers/objective/label स्वीकार करता है; delete के लिए terminal Session आवश्यक है। 24 घंटे निष्क्रिय रहने वाले Active Sessions, access/list/start के समय stale होते हैं, यदि कोई tool call चल रही हो तो यह बदलाव नहीं होता। stale Sessions दोबारा शुरू किए जा सकते हैं और history से सबसे पुराने पहले हटाए जा सकते हैं। हाल की सभी गतिविधियाँ शामिल करने के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `action` | `string` | required |  |
| `session_id` | `string \| null` | `null` |  |
| `label` | `string \| null` | `null` |  |
| `objective` | `string \| null` | `null` |  |
| `summary` | `string \| null` | `null` |  |
| `findings` | `array[string] \| null` | `null` |  |
| `next` | `string \| null` | `null` |  |
| `blockers` | `array[string] \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `plan_manage`

Explicit Logical Session के optional Goal mode को प्रबंधित करें। active plan, agent activity न होने के 15 मिनट बाद automatic continuation सक्षम करता है, अधिकतम 10 attempts तक। session_id वही durable id होना चाहिए जो session_manage ने लौटाया है। Actions: start, get, update, block, resume, finish, cancel. start के लिए objective और steps आवश्यक हैं; finish के लिए सभी steps completed या skipped होने चाहिए। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `action` | `string` | required |  |
| `session_id` | `string` | required |  |
| `objective` | `string \| null` | `null` |  |
| `steps` | `array[object] \| null` | `null` |  |
| `step_id` | `string \| null` | `null` |  |
| `status` | `string \| null` | `null` |  |
| `text` | `string \| null` | `null` |  |
| `note` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `audit_tail`

Recent local audit log entries पढ़ती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `lines` | `integer` | `100` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

## Shells और jobs

### `run_shell`

Local या remote machine पर एक non-interactive shell command चलाती है। शीघ्र समाप्त होने वाले build, test, package-manager, Git और inspection commands के लिए उपयोग करें। Long-running, interactive या streaming process के लिए `shell_start` या `job_start` उपयोग करें। Optional purpose/explanation fields execution का कारण बता सकते हैं। timed_out, truncated या persisted अनुपस्थित होने का अर्थ false है; stderr अनुपस्थित होने का अर्थ खाली है। सफल exit_code=0 का अर्थ data.ok=true है।

`persist_on_timeout=true` (डिफ़ॉल्ट false) होने पर वही कार्य समय-सीमा के बाद भी चलता रहता है और `job_id` लौटाता है। `job_tail` से स्थिति देखें; stdout और stderr संयुक्त हैं।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `command` | `string` | required |  |
| `cwd` | `string` | `"."` |  |
| `timeout_s` | `integer \| null` | `null` |  |
| `max_output_bytes` | `integer \| null` | `null` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `persist_on_timeout` | `boolean` | `false` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `run_python`

Local या remote machine पर short Python script लिखकर चलाती है। timed_out, truncated या persisted अनुपस्थित होने का अर्थ false है; stderr अनुपस्थित होने का अर्थ खाली है। सफल exit_code=0 का अर्थ data.ok=true है।

`persist_on_timeout=true` (डिफ़ॉल्ट false) होने पर वही कार्य समय-सीमा के बाद भी चलता रहता है और `job_id` लौटाता है। `job_tail` से स्थिति देखें; stdout और stderr संयुक्त हैं।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `code` | `string` | required |  |
| `cwd` | `string` | `"."` |  |
| `timeout_s` | `integer` | `60` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `persist_on_timeout` | `boolean` | `false` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `shell_start`

Local या remote machine पर persistent interactive shell शुरू करती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `cwd` | `string` | `"."` |  |
| `name` | `string \| null` | `null` |  |
| `command` | `string \| null` | `null` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `shell_send`

Persistent local/remote shell session को input भेजती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `session_id` | `string` | required |  |
| `input_text` | `string` | required |  |
| `enter` | `boolean` | `true` |  |
| `machine` | `string \| null` | `null` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `shell_read`

Persistent local/remote shell session का recent output पढ़ती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `session_id` | `string` | required |  |
| `lines` | `integer` | `200` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `shell_stop`

Persistent local/remote shell session समाप्त करती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `session_id` | `string` | required |  |
| `machine` | `string \| null` | `null` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `shell_list`

Local या remote machine पर persistent shell sessions सूचीबद्ध करती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `job_start`

Local या remote machine पर tracked long-running job शुरू करती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `command` | `string` | required |  |
| `cwd` | `string` | `"."` |  |
| `name` | `string \| null` | `null` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `job_list`

सक्रिय कार्य पहले दिखाने वाली संक्षिप्त सूची। next_offset से अगले पृष्ठ पर जाएँ; डेटा 32 KiB तक सीमित है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `include_finished` | `boolean` | `true` |  |
| `limit` | `integer` | `25` |  |
| `offset` | `integer` | `0` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `job_get`

किसी कार्य का पूरा विवरण प्राप्त करें, जिसमें आदेश, प्रगति और परिणाम शामिल हैं।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `job_id` | `string` | required |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `job_tail`

ट्रैक किए गए जॉब का हालिया आउटपुट और स्थिति पढ़ता है। पूर्ण मेटाडेटा के लिए verbose=true या job_get का उपयोग करें; log_truncated अनुपस्थित होने का अर्थ false है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `job_id` | `string` | required |  |
| `lines` | `integer` | `200` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `job_stop`

Tracked local/remote job रोकती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `job_id` | `string` | required |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `job_retry`

Stopped/exited tracked local/remote job पुनः शुरू करती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `job_id` | `string` | required |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

## Files और transfer

### `file_list`

Local या remote machine पर files और directories सूचीबद्ध करती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `path` | `string` | `"."` |  |
| `recursive` | `boolean` | `false` |  |
| `max_entries` | `integer` | `500` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_tree`

Local या remote machine पर compact directory tree लौटाती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `cwd` | `string` | `"."` |  |
| `depth` | `integer` | `3` |  |
| `max_entries` | `integer` | `500` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_glob`

Local या remote machine पर glob से paths खोजती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `pattern` | `string` | required |  |
| `cwd` | `string` | `"."` |  |
| `max_results` | `integer` | `500` |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_grep`

Local या remote machine पर file contents खोजती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `query` | `string` | required |  |
| `cwd` | `string` | `"."` |  |
| `glob` | `string \| null` | `null` |  |
| `regex` | `boolean` | `true` |  |
| `case_sensitive` | `boolean` | `true` |  |
| `max_results` | `integer \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_read`

Local या remote machine पर एक file या files की list पढ़ती है। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `path` | `string \| array[string]` | required |  |
| `start_line` | `integer \| null` | `null` |  |
| `end_line` | `integer \| null` | `null` |  |
| `binary_preview` | `string \| null` | `null` |  |
| `binary_preview_bytes` | `integer` | `256` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `image_view`

PNG, JPEG, GIF या WebP को native MCP image content के रूप में local या remote machine पर दिखाती है। Visual inspection के लिए `file_read` की बजाय उपयोग करें। Remote images existing file-transfer protocol reuse करती हैं, इसलिए worker को image-specific RPC नहीं चाहिए।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `path` | `string` | required |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_write`

Local या remote machine पर UTF-8 text file लिखती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `path` | `string` | required |  |
| `content` | `string` | required |  |
| `overwrite` | `boolean` | `true` |  |
| `encoding` | `string` | `"utf-8"` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_edit`

एक local/remote file पर एक या अधिक exact-text edits लागू करती है। हर edit में old, new और optional `replace_all` होता है; old को whitespace और indentation सहित exact match होना चाहिए।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `path` | `string` | required |  |
| `edits` | `array[TextEdit]` | required |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_delete`

Local/remote file या directory हटाती है। `recursive=false` files या empty directories हटाता है; non-empty directories के लिए `recursive=true` आवश्यक है और सावधानी से उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `path` | `string` | required |  |
| `recursive` | `boolean` | `false` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `file_patch`

Local या remote unified diff या file_patch envelope check और apply करती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `patch` | `string` | required |  |
| `cwd` | `string` | `"."` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `remote_transfer`

Controller और remote machines के बीच file या directory copy करने वाला tracked job शुरू करता है। दोनों transfer दिशाएँ connection टूटने पर resume होती हैं: uploads resumable raw-binary chunks उपयोग करते हैं और downloads अंतिम received byte से आगे बढ़ते हैं। transfer को `job_list`, `job_tail`, `job_stop` और `job_retry` से manage करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `source_path` | `string` | required |  |
| `destination_path` | `string` | required |  |
| `source_machine` | `string \| null` | `null` |  |
| `destination_machine` | `string \| null` | `null` |  |
| `overwrite` | `boolean` | `false` |  |
| `chunk_size` | `integer \| null` | `null` |  |
| `purpose` | `string \| null` | `null` |  |
| `explanation` | `string \| null` | `null` |  |
| `idempotency_key` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`source_machine` और `destination_machine` में से कम-से-कम एक देना जरूरी है। छोड़ा गया endpoint controller workspace को दर्शाता है; source file या directory हो सकता है।

### `link_create`

Local file के लिए temporary browser-accessible URL बनाती है। Default response attachment download है; browser या Markdown image में direct render के लिए `inline=true` करें। Links high-entropy token, TTL, optional download-count limit और explicit revocation से सुरक्षित public bearer URLs हैं।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `path` | `string` | required |  |
| `ttl_s` | `integer \| null` | `null` |  |
| `filename` | `string \| null` | `null` |  |
| `max_downloads` | `integer \| null` | `null` |  |
| `inline` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `link_list`

Generated local file download URLs सूचीबद्ध करती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `include_expired` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `link_revoke`

Generated local file download URL revoke करती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `token` | `string` | required |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

## Dynamic MCP gateway

### `mcp_manage`

Dynamic MCP servers के isolated environment/headers को register, list, get, enable, disable, refresh, remove या update करती है। Transport `stdio` के साथ command/args/cwd और `streamable_http` के साथ url उपयोग करें। Secret env/header values privately persist होते हैं और कभी लौटाए नहीं जाते। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `action` | `string` | required |  |
| `name` | `string \| null` | `null` |  |
| `transport` | `string \| null` | `null` |  |
| `command` | `string \| null` | `null` |  |
| `args` | `array[string] \| null` | `null` |  |
| `cwd` | `string \| null` | `null` |  |
| `url` | `string \| null` | `null` |  |
| `env` | `object \| null` | `null` |  |
| `headers` | `object \| null` | `null` |  |
| `enabled` | `boolean` | `true` |  |
| `overwrite` | `boolean` | `false` |  |
| `refresh` | `boolean` | `true` |  |
| `key` | `string \| null` | `null` |  |
| `value` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `mcp_tool_search`

Enabled dynamic MCP servers से cached lightweight tool summaries खोजती है। Dynamic tools इस server के `tools/list` में नहीं आतीं; call से पहले returned `<server>:<tool>` name को `mcp_tool_inspect` से inspect करें। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `query` | `string` | `""` |  |
| `server` | `string \| null` | `null` |  |
| `limit` | `integer` | `20` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `mcp_tool_inspect`

डायनामिक MCP टूल `<server>:<tool>` का पूरा कैश किया गया स्कीमा लौटाता है। Controller कैश को स्वचालित रूप से रीफ़्रेश करता है; mcp_manage से रीफ़्रेश किया जा सकता है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `name` | `string` | required |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `mcp_tool_call`

Cached dynamic MCP tool `<server>:<tool>` call करती है। पहले `mcp_tool_search` से discover और `mcp_tool_inspect` से schema inspect करें। External MCP connections केवल call की अवधि में खुलती हैं।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `name` | `string` | required |  |
| `arguments` | `object \| null` | `null` |  |
| `timeout_s` | `integer \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

## Browser automation

### `browser_session`

Local या remote persistent high-level browser sessions start, list, close या cleanup करती है। `start` URL खोल सकता है, persistent `profile_id` reuse कर सकता है या `storage_state_path` load कर सकता है; `close` storage state save कर सकता है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `action` | `string` | required |  |
| `session_id` | `string \| null` | `null` |  |
| `browser` | `string` | `"chromium"` |  |
| `headless` | `boolean` | `true` |  |
| `width` | `integer` | `1440` |  |
| `height` | `integer` | `1000` |  |
| `url` | `string \| null` | `null` |  |
| `wait_until` | `string` | `"domcontentloaded"` |  |
| `profile_id` | `string \| null` | `null` |  |
| `storage_state_path` | `string \| null` | `null` |  |
| `save_storage_state_path` | `string \| null` | `null` |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `browser_snapshot`

Persistent browser page capture करती है: title, URL, bounded visible text, `e1` जैसे stable short refs वाले interactive elements, recent page/network errors और optional screenshot path। Page navigate या नया snapshot होने तक refs को `browser_act` targets के रूप में सीधे उपयोग करें। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `session_id` | `string` | required |  |
| `page_id` | `string \| null` | `null` |  |
| `include_text` | `boolean` | `true` |  |
| `screenshot` | `boolean` | `true` |  |
| `full_page` | `boolean` | `false` |  |
| `max_text_chars` | `integer` | `100000` |  |
| `max_elements` | `integer` | `100` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `browser_act`

Persistent browser session में structured actions चलाती है। navigate, new_page, close_page, click, fill, type, select, press, check, uncheck, hover, wait, wait_for_text और wait_for_url support करती है। `target` `browser_snapshot` ref जैसे `e1` या CSS selector हो सकता है। High-level actions पर्याप्त न हों तभी `browser_run_script` उपयोग करें। पूरे नैदानिक मेटाडेटा के लिए verbose=true का उपयोग करें।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `session_id` | `string` | required |  |
| `actions` | `array[object]` | required |  |
| `page_id` | `string \| null` | `null` |  |
| `timeout_ms` | `integer` | `30000` |  |
| `machine` | `string \| null` | `null` |  |
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

### `browser_run_script`

Local या remote machine पर full Python Playwright script चलाती है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `script` | `string` | required |  |
| `cwd` | `string` | `"."` |  |
| `timeout_s` | `integer` | `60` |  |
| `machine` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।

## डेस्कटॉप जीयूआई स्वचालन

### `gui_list`

स्थानीय या दूरस्थ रूप से दृश्यमान डेस्कटॉप एप्लिकेशन विंडो और जीयूआई बैकएंड क्षमताओं की सूची बनाएं।

| पैरामीटर | प्रकार | आवश्यक/डिफ़ॉल्ट | विवरण |
|---|---|---|---|
| `machine` | `स्ट्रिंग \| शून्य` | `null` |  |
| `logical_session_id` | `स्ट्रिंग \| शून्य` | आवश्यक | इस टूल कॉल के लिए तार्किक सत्र। उस कार्य में काम करते समय session_manage द्वारा लौटाए गए session_id को पास करें। शून्य का उपयोग तभी करें जब कोई तार्किक सत्र सक्रिय न हो। यह वही टिकाऊ session_id है जिसका उपयोग session_manage द्वारा किया जाता है। |

OAuth क्षेत्र: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

जब `machine` की आपूर्ति की जाती है, तो कॉल के लिए अतिरिक्त रूप से `remote:use` की आवश्यकता होती है और यह रिमोट वर्कर प्रोटोकॉल के माध्यम से चलता है।

### `gui_state`

कार्य करने से पहले एक डेस्कटॉप विंडो का निरीक्षण करें। इसके एक्सेसिबिलिटी तत्वों के साथ-साथ एक वैकल्पिक देशी एमसीपी स्क्रीनशॉट और एक अल्पकालिक स्टेट_आईडी लौटाता है। element_id क्रियाओं को प्राथमिकता दें; समन्वित क्रियाएं प्रेक्षित विंडो से संबंधित होती हैं और यदि विंडो स्थानांतरित हो जाती है या उसका आकार बदल जाता है तो उन्हें अस्वीकार कर दिया जाता है। सहेजे गए अवलोकन के सापेक्ष बदलाव पाने के लिए previous_state_id दें; उपलब्ध न होने या छोटा न होने पर पूरा अवलोकन लौटता है। क्रियाओं के लिए हमेशा नई state_id प्रयोग करें।

| पैरामीटर | प्रकार | आवश्यक/डिफ़ॉल्ट | विवरण |
|---|---|---|---|
| `window_id` | `string` | आवश्यक |  |
| `screenshot` | `boolean` | `true` |  |
| `include_elements` | `boolean` | `true` |  |
| `max_elements` | `integer` | `300` |  |
| `max_depth` | `integer` | `12` |  |
| `machine` | `स्ट्रिंग \| शून्य` | `null` |  |
| `previous_state_id` | `string \| null` | `null` |  |
| `logical_session_id` | `स्ट्रिंग \| शून्य` | आवश्यक | इस टूल कॉल के लिए तार्किक सत्र। उस कार्य में काम करते समय session_manage द्वारा लौटाए गए session_id को पास करें। शून्य का उपयोग तभी करें जब कोई तार्किक सत्र सक्रिय न हो। यह वही टिकाऊ session_id है जिसका उपयोग session_manage द्वारा किया जाता है। |

OAuth क्षेत्र: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

जब `machine` की आपूर्ति की जाती है, तो कॉल के लिए अतिरिक्त रूप से `remote:use` की आवश्यकता होती है और यह रिमोट वर्कर प्रोटोकॉल के माध्यम से चलता है।

### `gui_action`

स्थानीय या दूरस्थ रूप से एक ताज़ा gui_state अवलोकन के विरुद्ध GUI क्रियाएँ निष्पादित करें। State_id एकल-उपयोग है। सिमेंटिक element_id लक्ष्यीकरण को प्राथमिकता दें; कच्चे x/y निर्देशांक विंडो-सापेक्ष हैं। समर्थित क्रियाएँ क्लिक, डबल_क्लिक, राइट_क्लिक, मूव, स्क्रॉल, ड्रैग, टाइप, कुंजी, सेट_वैल्यू, फोकस और प्रतीक्षा हैं। भौतिक पॉइंटर का उपयोग किए बिना सिमेंटिक सक्रियण के लिए element_id के साथ invoke प्रयोग करें। select, expand और collapse भी element_id के साथ भौतिक पॉइंटर के बिना उपलब्ध हैं; असमर्थित नियंत्रण स्पष्ट त्रुटि देते हैं।

| पैरामीटर | प्रकार | आवश्यक/डिफ़ॉल्ट | विवरण |
|---|---|---|---|
| `window_id` | `string` | आवश्यक |  |
| `state_id` | `string` | आवश्यक |  |
| `actions` | `array[GuiAction]` | आवश्यक |  |
| `machine` | `स्ट्रिंग \| शून्य` | `null` |  |
| `logical_session_id` | `स्ट्रिंग \| शून्य` | आवश्यक | इस टूल कॉल के लिए तार्किक सत्र। उस कार्य में काम करते समय session_manage द्वारा लौटाए गए session_id को पास करें। शून्य का उपयोग तभी करें जब कोई तार्किक सत्र सक्रिय न हो। यह वही टिकाऊ session_id है जिसका उपयोग session_manage द्वारा किया जाता है। |

OAuth क्षेत्र: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

जब `machine` की आपूर्ति की जाती है, तो कॉल के लिए अतिरिक्त रूप से `remote:use` की आवश्यकता होती है और यह रिमोट वर्कर प्रोटोकॉल के माध्यम से चलता है।

## Remote worker administration

### `remote_list`

पंजीकृत remote workers, उनकी स्थिति और संसाधन उपयोग की सूची दिखाता है। verbose=true निदान टेलीमेट्री शामिल करता है।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `verbose` | `boolean` | `false` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

### `remote_manage`

action=invite, reset, revoke या rename से remote workers manage करती है। invite name/workdir/ttl_s/max_uses स्वीकार करता है; revoke को machine; rename को machine और new_name चाहिए। max_uses का डिफ़ॉल्ट मान 1 है। reset के लिए machine आवश्यक है; यह worker को डिस्कनेक्ट किए बिना queued और सुरक्षित रूप से रद्द किए जा सकने वाले सक्रिय control requests हटाता है, जबकि शुरू हो चुके protected operations सुरक्षित रहते हैं।

| Parameter | Type | Required/default | Description |
|---|---|---|---|
| `action` | `string` | required |  |
| `name` | `string \| null` | `null` |  |
| `workdir` | `string \| null` | `null` |  |
| `ttl_s` | `integer \| null` | `null` |  |
| `max_uses` | `integer` | `1` |  |
| `machine` | `string \| null` | `null` |  |
| `new_name` | `string \| null` | `null` |  |
| `logical_session_id` | `string \| null` | required | इस tool call के लिए Logical Session। task पर काम करते समय session_manage से मिला session_id दें। null केवल तब दें जब कोई Logical Session सक्रिय न हो। |

OAuth scopes: `shell:read, shell:write, shell:execute, browser:use, file:share, remote:use`.

`machine` देने पर call को अतिरिक्त `remote:use` चाहिए और वह remote worker protocol के जरिए चलता है।
