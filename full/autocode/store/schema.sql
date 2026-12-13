-- autoCode 数据模型（架构设计 §7，P0 冻结口径）
-- 执行约定：
--   * 连接工厂 autocode/store/db.py 统一设 per-thread + WAL + foreign_keys=ON + busy_timeout=5000；
--     PRAGMA 必须在事务外设置（WAL 切换在事务内会静默失败）。
--   * 禁 INSERT OR REPLACE；子表重跑一律 ON CONFLICT DO UPDATE（R6）。
--   * 所有写入走参数化 SQL，禁止字符串拼值。
-- 幂等：全部 CREATE ... IF NOT EXISTS，可重复 executescript。

-- ── 题库（v12）────────────────────────────────────────────────────────────
-- 一个库一组题目。两类：
--   temp      —— 默认题库：所有登录账号可增删，最多 AUTOCODE_BANK_CAP（默认 100）道；
--   permanent —— 永久库：只有管理员可增删，不限数量，任何操作都不自动删题。
-- 权限判定只在服务端做（见 app/banks.can_manage），前端置灰按钮只是提示。
CREATE TABLE IF NOT EXISTS banks (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL DEFAULT 'temp',                      -- temp / permanent
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

-- 默认题库必须存在：老库的题在迁移时全部回填 bank_id=1。
-- ON CONFLICT 不带目标：id 或 name 撞上都不报错（幂等，每次启动都会执行）。
INSERT INTO banks(id, name, kind, created_by, created_at)
VALUES(1, '默认题库', 'temp', '', strftime('%Y-%m-%dT%H:%M:%S+00:00','now'))
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS problems (
  id INTEGER PRIMARY KEY,
  bank_id INTEGER NOT NULL DEFAULT 1,                     -- 所属题库；1 = 默认题库
  title TEXT NOT NULL,
  source TEXT,
  source_id TEXT,
  statement_md TEXT NOT NULL,
  -- 手工导入去重：NULL 索引拦不住，故用 STORED 生成列 + UNIQUE。
  -- 唯一性按「库内」算：同一道题可以在默认题库和永久库各存一份。
  statement_key TEXT GENERATED ALWAYS AS (substr(statement_md, 1, 500)) STORED,
  spec_json TEXT,
  tags_json TEXT,
  tier TEXT,                                              -- A/B/C
  status TEXT NOT NULL DEFAULT 'draft',                   -- draft/preparing/prepared/failed
  failed_stage TEXT,
  lang_available TEXT,
  analysis_json TEXT,                                     -- LLM 题解（结构化）
  data_plan_json TEXT,                                    -- LLM 数据计划 + 实际产出（分组/档位/条数）
  artifact_version INTEGER,                               -- 产出它的流程版本；NULL/低于当前版=旧版待升级
  algorithm_tags TEXT,                                    -- 受控词表标签 JSON
  repair_json TEXT,                                       -- 题面/样例补全结果（图内规则 + 修正后的样例 + 依据）
  created_at TEXT,
  updated_at TEXT,
  UNIQUE(bank_id, statement_key)
);
-- 注：problems 的 (bank_id, id DESC) 索引由 store/db.py 在迁移之后统一创建。
-- 不能写在这里：老库的 problems 还没有 bank_id 列，executescript 会当场报错。

CREATE UNIQUE INDEX IF NOT EXISTS ux_src
  ON problems(source, source_id) WHERE source_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS problem_figures (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  label TEXT NOT NULL,                                    -- fig_3（PDF 内全局图块编号）
  page INTEGER NOT NULL,                                  -- 1-based 页码
  bbox_json TEXT NOT NULL,                                -- [x0,y0,x1,y1]，单位 pt
  path TEXT NOT NULL,                                     -- 相对项目根的图片路径
  kind TEXT,                                              -- bitmap/vector/page
  width REAL,
  height REAL,
  after_line INTEGER DEFAULT 0,                           -- 插入位置：题面内第 N 行之后（0=题首）
  after_text TEXT NOT NULL DEFAULT '',                    -- 该行的原文片段：行号会随抽取规则漂移，靠它重新定位
  ordinal INTEGER NOT NULL DEFAULT 1,                     -- 同题内展示顺序
  inner_text TEXT NOT NULL DEFAULT '',                    -- 图里抽出的文字（按坐标重排）：正文抽不到、但规则常在图里
  created_at TEXT,
  UNIQUE(problem_id, label),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS test_cases (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  layer TEXT NOT NULL,        -- sample/boundary/exhaustive/stress/adversarial
  ordinal INTEGER NOT NULL,   -- 重跑不乱序
  input_data TEXT NOT NULL,
  input_hash TEXT NOT NULL,
  expected_output TEXT,
  source_of_truth TEXT CHECK(source_of_truth IN ('oracle','dual_impl','reference','sample','hand')),
  trust_level TEXT CHECK(trust_level IN ('oracle','cross_verified','reference_only','conflict')),
  seed INTEGER,
  size_class TEXT,
  verified_at TEXT,
  -- v2：数据来源（generated=生成器产出；user=用户合并进来的）
  source TEXT NOT NULL DEFAULT 'generated',
  UNIQUE(problem_id, layer, input_hash),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);
-- 业务规则（代码层硬约束，SQL 层不重复实现）：
--   * layer='stress' 禁 source_of_truth='reference'
--   * output_type!='any_solution' 且 expected_output IS NULL 时禁 status='prepared'

CREATE TABLE IF NOT EXISTS reference_solutions (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  lang TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'reference',                 -- reference | brute
  code TEXT NOT NULL,
  verified INTEGER NOT NULL DEFAULT 0,
  verify_record TEXT,                                     -- JSON：{small_cases,max_n_covered,large_cases_dual,disagreements}
  artifact_version INTEGER NOT NULL DEFAULT 1,
  approach TEXT,                                          -- 解法思路（DP/贪心/线段树…）
  complexity TEXT,                                        -- 复杂度声明
  is_primary INTEGER NOT NULL DEFAULT 0,                  -- 期望输出采用的解
  samples_expected INTEGER,
  verification_level TEXT DEFAULT 'cross_verified',        -- cross_verified | reference_only
  degrade_reason TEXT,
  line_notes_json TEXT,                                    -- 仅主语言 Python
  created_at TEXT,
  UNIQUE(problem_id, lang, role),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS generators (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  lang TEXT DEFAULT 'python',
  code TEXT NOT NULL,
  verified INTEGER NOT NULL DEFAULT 0,
  artifact_version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT,
  UNIQUE(problem_id, lang),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS hints (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  level INTEGER NOT NULL,
  content TEXT NOT NULL,
  quality_flag INTEGER DEFAULT 0,
  flagged_reason TEXT,
  gen_batch_id TEXT,
  approach TEXT NOT NULL DEFAULT '',                       -- 该提示对应的解法（空=旧数据/未标注）
  is_active INTEGER DEFAULT 1,
  regenerated_at TEXT,
  UNIQUE(problem_id, level, gen_batch_id),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS study_records (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  ts TEXT NOT NULL,
  lang TEXT NOT NULL,
  code TEXT NOT NULL,
  verdict TEXT NOT NULL,                                  -- ac/wa/tle/re/ce/partial/system_error
  is_system_fault INTEGER NOT NULL DEFAULT 0,              -- 1=排除出一切学习统计
  failed_case_original_id INTEGER,
  evidence_json TEXT,
  diagnosis_json TEXT,
  saw_answer INTEGER DEFAULT 0,
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS ix_records ON study_records(problem_id, ts DESC);

CREATE TABLE IF NOT EXISTS run_results (
  id INTEGER PRIMARY KEY,
  record_id INTEGER NOT NULL,
  case_id INTEGER NOT NULL,
  verdict TEXT,
  elapsed_ms REAL,
  output_head TEXT,
  FOREIGN KEY(record_id) REFERENCES study_records(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS problem_stage_runs (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  stage TEXT NOT NULL,
  attempt INTEGER,
  started_at TEXT,
  finished_at TEXT,
  error_text TEXT,
  output_ref TEXT
);

-- 每步产物的「有效性账本」：断点续跑只认这里 status='ok' 且指纹匹配的行。
-- 不存产物正文（正文在 generators / reference_solutions / test_cases 等各自的表里），
-- 只存「这一步在什么输入下做成功了」，避免同一份内容在两个地方各写一遍后不同步。
-- source_hash 变了（题面/样例/spec 改动）⇒ 这一步自动过期，重跑会真正重算。
CREATE TABLE IF NOT EXISTS prep_stage_artifacts (
  problem_id INTEGER NOT NULL,
  stage TEXT NOT NULL,
  source_hash TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'failed',   -- ok / failed
  detail TEXT NOT NULL DEFAULT '',
  error_text TEXT NOT NULL DEFAULT '',
  created_at TEXT,
  updated_at TEXT,
  PRIMARY KEY(problem_id, stage),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS problem_progress (
  problem_id INTEGER PRIMARY KEY,
  unlocked_hint_level INTEGER DEFAULT 0,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS problem_drafts (
  problem_id INTEGER NOT NULL,
  lang TEXT NOT NULL,
  code TEXT,
  updated_at TEXT,
  PRIMARY KEY(problem_id, lang)
);

CREATE TABLE IF NOT EXISTS similar_problems (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  url TEXT NOT NULL,
  title TEXT,
  platform TEXT,
  note TEXT,
  link_verified INTEGER DEFAULT 0,
  UNIQUE(problem_id, url),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER,
  stage TEXT,
  attempt INTEGER,
  ok INTEGER NOT NULL DEFAULT 0,
  error_kind TEXT,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  reasoning_tokens INTEGER NOT NULL DEFAULT 0,
  cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
  total_tokens INTEGER NOT NULL DEFAULT 0,
  elapsed_ms REAL NOT NULL DEFAULT 0,
  tag TEXT,
  prompt_hash TEXT NOT NULL DEFAULT '',                    -- 模板指纹（sha256 前 16 位），老库走 ensure_columns 补列
  model TEXT NOT NULL DEFAULT '',                          -- 实际调用的模型名（v13：换 pro 兜底后可对账）
  created_at TEXT,
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_llm_calls_problem_stage ON llm_calls(problem_id, stage);

CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER PRIMARY KEY,
  applied_at TEXT
);

-- ── v2 新增（数据管理）：导出历史 + 生成任务持久化 ──────────────────────────
-- 幂等追加：老库执行本段不会破坏既有数据（CREATE ... IF NOT EXISTS）。

CREATE TABLE IF NOT EXISTS export_history (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  version INTEGER NOT NULL,
  filename TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  cases INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_export_problem ON export_history(problem_id, id DESC);

CREATE TABLE IF NOT EXISTS generation_jobs (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  status TEXT NOT NULL,           -- queued | running | done | failed
  budget INTEGER NOT NULL DEFAULT 30,
  os_pid INTEGER,
  error TEXT,
  queued_at TEXT NOT NULL DEFAULT '',   -- 入队时间；started_at 只记真正开跑时间
  started_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_problem ON generation_jobs(problem_id, id DESC);
-- 队列取队头 / 算位次都按 (status, id) 走
CREATE INDEX IF NOT EXISTS idx_jobs_queue ON generation_jobs(status, id);

CREATE INDEX IF NOT EXISTS idx_cases_problem_layer ON test_cases(problem_id, layer);
CREATE INDEX IF NOT EXISTS idx_solutions_problem_lang ON reference_solutions(problem_id, lang);

-- B2：一个题号下的导出必须唯一（并发导出撞号由数据库兜底）
CREATE UNIQUE INDEX IF NOT EXISTS ux_export_version ON export_history(problem_id, version);

-- ── 建模对话（教学层，与出题流水线完全独立）─────────────────────────────────
-- 引导树是"教学资产"：可重生成、可人工改、有版本，因此单独成表而不是塞进 problems。
CREATE TABLE IF NOT EXISTS problem_guides (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  tree_json TEXT NOT NULL,                        -- 规范 v1，见 app/guide_service.py
  status TEXT NOT NULL DEFAULT 'draft',           -- draft（待审）| ready（学生可用）| retired
  source TEXT NOT NULL DEFAULT 'llm',             -- llm | manual
  model TEXT NOT NULL DEFAULT '',
  note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(problem_id, version),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_guides_problem ON problem_guides(problem_id, version DESC);
-- 一题最多一棵 ready 树：否则学生进来不知道走哪棵
CREATE UNIQUE INDEX IF NOT EXISTS ux_guides_ready ON problem_guides(problem_id) WHERE status='ready';

CREATE TABLE IF NOT EXISTS tutor_sessions (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  guide_id INTEGER NOT NULL,
  student TEXT NOT NULL DEFAULT 'local',          -- 单机无登录；留字段便于将来多学生
  state_json TEXT NOT NULL,                       -- 走到哪层/哪节点/已填几格
  status TEXT NOT NULL DEFAULT 'active',          -- active | done | abandoned
  llm_calls INTEGER NOT NULL DEFAULT 0,           -- 本次会话判定调用次数（计费口径）
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE,
  FOREIGN KEY(guide_id) REFERENCES problem_guides(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_tutor_session_problem ON tutor_sessions(problem_id, status, id DESC);

-- 逐句留痕：用于复盘、回看历史、统计"哪个节点全班都卡住"
CREATE TABLE IF NOT EXISTS tutor_turns (
  id INTEGER PRIMARY KEY,
  session_id INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  role TEXT NOT NULL,                             -- teacher | student | system
  content TEXT NOT NULL,
  layer INTEGER NOT NULL DEFAULT 0,
  node_id TEXT NOT NULL DEFAULT '',
  verdict TEXT NOT NULL DEFAULT '',               -- pass | fail | unfilled（代填记未过）
  created_at TEXT NOT NULL,
  FOREIGN KEY(session_id) REFERENCES tutor_sessions(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_tutor_turn_session ON tutor_turns(session_id, seq);

-- ── 题面原版排版（只负责显示，不参与 LLM / 导出）────────────────────────────
-- 一题可能跨多页，所以按“页面切片”逐条存；path 指向 PDF 导出的 SVG（失败时为 PNG）。
-- `statement_md` 保持原样：模型、搜索、复制与导出仍使用文本，避免显示改动影响出题链路。
CREATE TABLE IF NOT EXISTS problem_layouts (
  id INTEGER PRIMARY KEY,
  problem_id INTEGER NOT NULL,
  ordinal INTEGER NOT NULL,                         -- 题面内第几页切片，从 1 开始
  source_page INTEGER NOT NULL,                     -- 原 PDF 页码，从 1 开始
  bbox_json TEXT NOT NULL,                          -- [x0,y0,x1,y1]，单位 pt
  path TEXT NOT NULL,                               -- /assets/<卷>/layout/<题>-p<页>.svg
  format TEXT NOT NULL DEFAULT 'svg',               -- svg | png
  width_pt REAL NOT NULL DEFAULT 0,
  height_pt REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(problem_id, ordinal),
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_problem_layouts ON problem_layouts(problem_id, ordinal);

-- 助教问答留痕（2026-12-09）：题目详情页「助教」标签页，一问一答各存一条。
-- user 字段为登录账号扩展位（当前 web 层无账号区分，统一 default）。
CREATE TABLE IF NOT EXISTS ta_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  problem_id INTEGER NOT NULL,
  user TEXT NOT NULL DEFAULT 'default',
  role TEXT NOT NULL,                               -- user | ta
  content TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(problem_id) REFERENCES problems(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_ta_messages ON ta_messages(problem_id, user, id);
