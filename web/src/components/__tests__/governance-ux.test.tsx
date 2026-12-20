import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";

// Vitest compiles TSX with classic React.createElement under Next.js tsconfig ("jsx": "preserve").
(globalThis as unknown as { React: typeof React }).React = React;

import { ChatPane } from "@/components/ChatPane";
import { AuditPanel } from "@/components/admin/AuditPanel";
import { DraftReviewModal } from "@/components/admin/DraftReviewModal";
import { ModelsPanel } from "@/components/admin/ModelsPanel";
import { SemanticCatalogPanel } from "@/components/admin/SemanticCatalogPanel";
import { UsersRolesPanel } from "@/components/admin/UsersRolesPanel";
import { ColumnCheckboxMatrix, SearchableTableSelect } from "@/components/admin/pickers";
import { api } from "@/lib/api";
import type {
  AuthUser,
  CatalogSummary,
  DraftPreviewResponse,
  ModelsConfigResponse,
  RolePolicyItem,
  SemanticTableFull,
} from "@/lib/types";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const MOCK_TABLES: SemanticTableFull[] = [
  {
    id: "t1",
    datasource_id: "ds1",
    dialect: "doris",
    table_fqn: "ads_google_ads_realtime_daily",
    display_name: "Google 实时日表",
    description: "近7日实时消耗",
    synonyms: [],
    table_role: "fact",
    primary_key: ["stat_date"],
    partition_column: "stat_date",
    partition_format: "date",
    max_partition_span_days: 90,
    status: "certified",
    metadata_json: {},
    columns: [
      {
        column_name: "stat_date",
        data_type: "date",
        logical_type: "temporal",
        description: "统计日期",
        synonyms: [],
        additivity: "none",
        is_nullable: false,
        is_primary_key: true,
        is_partition_key: true,
        is_time_column: true,
        is_pii: false,
        is_forbidden: false,
        status: "certified",
      },
      {
        column_name: "ads_secret_file_name",
        data_type: "varchar(255)",
        logical_type: "dimension",
        description: "密钥文件名",
        synonyms: [],
        additivity: "none",
        is_nullable: true,
        is_primary_key: false,
        is_partition_key: false,
        is_time_column: false,
        is_pii: true,
        is_forbidden: true,
        status: "certified",
      },
    ],
  },
  {
    id: "t2",
    datasource_id: "ds2",
    dialect: "mysql",
    table_fqn: "country_info",
    display_name: "国家码字典表",
    description: "国家中英文映射",
    synonyms: [],
    table_role: "dimension",
    primary_key: ["country_code"],
    partition_column: null,
    partition_format: "date",
    max_partition_span_days: null,
    status: "certified",
    metadata_json: {},
    columns: [],
  },
];

const MOCK_USER: AuthUser = {
  id: "u1",
  email: "admin@test.local",
  display_name: "测试管理员",
  dept_id: "platform",
  requested_dept: "",
  apply_reason: "",
  is_admin: true,
  status: "active",
  roles: ["admin_analyst"],
  table_grants_summary: [
    {
      table_fqn: "ads_google_ads_realtime_daily",
      allowed_columns: ["stat_date"],
      pii_columns: [],
      row_filters: [],
    },
  ],
};

const MOCK_CATALOG: CatalogSummary = {
  tables: [
    {
      table_fqn: "ads_google_ads_realtime_daily",
      display_name: "Google 实时日表",
      description: "实时投放消耗",
      dialect: "doris",
    },
    {
      table_fqn: "country_info",
      display_name: "国家码字典表",
      description: "国家信息",
      dialect: "mysql",
    },
  ],
  metrics: [
    {
      name: "ad_spend",
      display_name: "广告总消耗",
      description: "微单位除以 1e6",
      additivity: "additive",
      unit: "USD",
    },
  ],
  starter_prompts: ["查看近 7 天消耗趋势"],
};

describe("shared governance pickers", () => {
  it("filters searchable tables and supports manual input fallback", () => {
    const onChange = vi.fn();
    render(
      <SearchableTableSelect
        tables={MOCK_TABLES}
        value=""
        onChange={onChange}
        allowWildcard
        allowManualFallback
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "选择数据表" }));
    fireEvent.change(screen.getByPlaceholderText(/搜索中文名/), {
      target: { value: "国家" },
    });
    expect(screen.getByText("国家码字典表")).toBeInTheDocument();
    expect(screen.queryByText("Google 实时日表")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("国家码字典表"));
    expect(onChange).toHaveBeenCalledWith("country_info");

    fireEvent.click(screen.getByRole("button", { name: "选择数据表" }));
    fireEvent.click(screen.getByText("表未录入？切换手动输入"));
    const input = screen.getByRole("textbox", { name: "选择数据表" });
    fireEvent.change(input, { target: { value: "raw_table" } });
    expect(onChange).toHaveBeenLastCalledWith("raw_table");
  });

  it("locks is_forbidden columns inside ColumnCheckboxMatrix", () => {
    const onChange = vi.fn();
    render(
      <ColumnCheckboxMatrix
        columns={MOCK_TABLES[0].columns}
        selected={[]}
        onChange={onChange}
        lockForbidden
        label="允许查询列"
      />,
    );

    const checkboxes = screen.getAllByRole("checkbox");
    expect(checkboxes[0]).not.toBeDisabled();
    expect(checkboxes[1]).toBeDisabled();
    expect(screen.getByText("禁查")).toBeInTheDocument();

    fireEvent.click(screen.getByText("全选可用列"));
    expect(onChange).toHaveBeenCalledWith(["stat_date"]);
  });
});

describe("ModelsPanel profile pool and anti-autofill", () => {
  it("filters role dropdowns by model_type and applies anti-autofill attributes", async () => {
    const mockModels: ModelsConfigResponse = {
      profiles: [
        {
          id: "prof_chat_1",
          name: "DeepSeek-Main",
          model_type: "chat",
          base_url: "https://api.deepseek.com/v1",
          model: "deepseek-chat",
          has_api_key: true,
          api_key_preview: "sk-****1234",
          timeout_sec: 60,
          max_retries: 2,
          description: "主力对话模型",
          bound_roles: ["default"],
          created_by: "u1",
          updated_by: "u1",
          created_at: "2026-12-20T00:00:00Z",
          updated_at: "2026-12-20T00:00:00Z",
        },
        {
          id: "prof_emb_1",
          name: "Jina-Embed-Small",
          model_type: "embedding",
          base_url: "https://api.jina.ai/v1",
          model: "jina-embeddings-v5-text-small",
          has_api_key: true,
          api_key_preview: "jina-****9999",
          timeout_sec: 30,
          max_retries: 2,
          description: "向量检索模型",
          bound_roles: ["embed"],
          created_by: "u1",
          updated_by: "u1",
          created_at: "2026-12-20T00:00:00Z",
          updated_at: "2026-12-20T00:00:00Z",
        },
      ],
      slots: [
        {
          role_key: "default",
          enabled: true,
          profile_id: "prof_chat_1",
          bound_profile_name: "DeepSeek-Main",
          base_url: null,
          model: null,
          has_api_key: true,
          api_key_preview: "sk-****1234",
          timeout_sec: null,
          max_retries: null,
          source: "db",
          effective_enabled: true,
          effective_base_url: "https://api.deepseek.com/v1",
          effective_model: "deepseek-chat",
          effective_has_api_key: true,
          updated_by: "u1",
          updated_at: "2026-12-20T00:00:00Z",
        },
        {
          role_key: "reasoning",
          enabled: true,
          profile_id: null,
          bound_profile_name: null,
          base_url: null,
          model: null,
          has_api_key: false,
          api_key_preview: null,
          timeout_sec: null,
          max_retries: null,
          source: "env",
          effective_enabled: true,
          effective_base_url: "https://api.deepseek.com/v1",
          effective_model: "deepseek-chat",
          effective_has_api_key: true,
          updated_by: "",
          updated_at: null,
        },
        {
          role_key: "fast",
          enabled: true,
          profile_id: null,
          bound_profile_name: null,
          base_url: null,
          model: null,
          has_api_key: false,
          api_key_preview: null,
          timeout_sec: null,
          max_retries: null,
          source: "env",
          effective_enabled: true,
          effective_base_url: "https://api.deepseek.com/v1",
          effective_model: "deepseek-chat",
          effective_has_api_key: true,
          updated_by: "",
          updated_at: null,
        },
        {
          role_key: "judge",
          enabled: true,
          profile_id: null,
          bound_profile_name: null,
          base_url: null,
          model: null,
          has_api_key: false,
          api_key_preview: null,
          timeout_sec: null,
          max_retries: null,
          source: "env",
          effective_enabled: true,
          effective_base_url: "https://api.deepseek.com/v1",
          effective_model: "deepseek-chat",
          effective_has_api_key: true,
          updated_by: "",
          updated_at: null,
        },
        {
          role_key: "embed",
          enabled: true,
          profile_id: "prof_emb_1",
          bound_profile_name: "Jina-Embed-Small",
          base_url: null,
          model: null,
          has_api_key: true,
          api_key_preview: "jina-****9999",
          timeout_sec: null,
          max_retries: null,
          source: "db",
          effective_enabled: true,
          effective_base_url: "https://api.jina.ai/v1",
          effective_model: "jina-embeddings-v5-text-small",
          effective_has_api_key: true,
          updated_by: "u1",
          updated_at: "2026-12-20T00:00:00Z",
        },
      ],
      embed_index_status: {
        indexed_models: ["jina-embeddings-v5-text-small"],
        total_vectors: 100,
        active_embed_model: "jina-embeddings-v5-text-small",
        embed_rebuild_recommended: false,
      },
      embed_rebuild_recommended: false,
    };

    vi.spyOn(api, "getModelsConfig").mockResolvedValue(mockModels);
    render(<ModelsPanel onToast={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText("DeepSeek-Main")).toBeInTheDocument();
    });

    const reasoningSelect = screen.getByLabelText("绑定 主脑推理 (Reasoning)");
    expect(within(reasoningSelect).getByText(/DeepSeek-Main/)).toBeInTheDocument();
    expect(within(reasoningSelect).queryByText(/Jina-Embed-Small/)).not.toBeInTheDocument();

    const embedSelect = screen.getByLabelText("绑定 语义向量检索 (Embed · 显式开关)");
    expect(within(embedSelect).getByText(/Jina-Embed-Small/)).toBeInTheDocument();
    expect(within(embedSelect).queryByText(/DeepSeek-Main/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /新增模型/ }));
    const dialog = screen.getByRole("dialog", { name: "新增模型档案" });
    const form = dialog.querySelector("form");
    expect(form).toHaveAttribute("autocomplete", "off");

    const nameInput = within(dialog).getByLabelText(/配置名称/);
    const keyInput = within(dialog).getByLabelText(/^API Key/);
    const modelInput = within(dialog).getByLabelText(/模型标识/);

    expect(nameInput).toHaveAttribute("name", "dp_profile_display_name");
    expect(nameInput).toHaveAttribute("autocomplete", "off");
    expect(modelInput).toHaveAttribute("name", "dp_llm_model_identifier");
    expect(modelInput).toHaveAttribute("autocomplete", "off");
    expect(keyInput).toHaveAttribute("name", "dp_llm_secret_token");
    expect(keyInput).toHaveAttribute("autocomplete", "new-password");
    expect(keyInput).toHaveAttribute("readonly");
  });
});

describe("DraftReviewModal selective commit", () => {
  it("pre-selects new and drifted tables and commits only selected tables with matching anchors", async () => {
    const preview: DraftPreviewResponse = {
      datasource_id: "ds1",
      datasource_name: "doris_tianji_bi",
      dialect: "doris",
      tables: [
        {
          table: { ...MOCK_TABLES[0], table_fqn: "tbl_new", display_name: "新增表" },
          sync_state: "new",
          existing_table_id: null,
          existing_status: null,
          added_columns: ["stat_date"],
          removed_columns: [],
        },
        {
          table: { ...MOCK_TABLES[0], table_fqn: "tbl_drifted", display_name: "漂移表" },
          sync_state: "drifted",
          existing_table_id: "id-d",
          existing_status: "certified",
          added_columns: ["new_col"],
          removed_columns: [],
        },
        {
          table: { ...MOCK_TABLES[1], table_fqn: "tbl_same", display_name: "未变化表" },
          sync_state: "unchanged",
          existing_table_id: "id-s",
          existing_status: "certified",
          added_columns: [],
          removed_columns: [],
        },
      ],
      anchors: [
        { table_fqn: "tbl_new", column_name: "country", raw_value: "US", display_label: null, frequency: 10 },
        { table_fqn: "tbl_drifted", column_name: "country", raw_value: "JP", display_label: null, frequency: 5 },
        { table_fqn: "tbl_same", column_name: "country", raw_value: "DE", display_label: null, frequency: 2 },
      ],
      sampling_circuit_opened: false,
      errors: [],
    };

    const commitSpy = vi.spyOn(api, "draftCommitDatasource").mockResolvedValue({
      datasource_id: "ds1",
      target_status: "draft",
      tables_committed: 1,
      columns_committed: 2,
      value_anchors_upserted: 1,
      drifted_tables: 0,
      warnings: [],
      embedding_result: null,
    });

    const onCommitted = vi.fn();
    render(
      <DraftReviewModal
        preview={preview}
        onClose={vi.fn()}
        onCommitted={onCommitted}
        onJumpToSemantic={vi.fn()}
      />,
    );

    const newCb = screen.getByRole("checkbox", { name: "勾选表 tbl_new" });
    const driftedCb = screen.getByRole("checkbox", { name: "勾选表 tbl_drifted" });
    const sameCb = screen.getByRole("checkbox", { name: "勾选表 tbl_same" });

    expect(newCb).toBeChecked();
    expect(driftedCb).toBeChecked();
    expect(sameCb).not.toBeChecked();

    fireEvent.click(driftedCb);
    expect(driftedCb).not.toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: /确认入库 \(1 张表\)/ }));

    await waitFor(() => {
      expect(commitSpy).toHaveBeenCalledTimes(1);
    });
    expect(commitSpy).toHaveBeenCalledWith("ds1", {
      tables: [expect.objectContaining({ table_fqn: "tbl_new" })],
      anchors: [expect.objectContaining({ table_fqn: "tbl_new", raw_value: "US" })],
      target_status: "draft",
      rebuild_embeddings: true,
    });
    expect(onCommitted).toHaveBeenCalledTimes(1);
  });
});

describe("UsersRolesPanel Master-Detail roles layout", () => {
  it("switches selected role and shows its table grants in the detail pane", async () => {
    const roles: RolePolicyItem[] = [
      {
        id: "r1",
        role_key: "admin_analyst",
        display_name: "全量分析师",
        description: "可查全量分析表",
        is_system: true,
        table_grants: [
          {
            table_fqn: "ads_google_ads_realtime_daily",
            allowed_columns: ["stat_date"],
            pii_columns: [],
            required_rls_columns: [],
            fixed_row_filters: [],
            allow_all_rows: true,
          },
        ],
      },
      {
        id: "r2",
        role_key: "geo_viewer",
        display_name: "国家字典专员",
        description: "仅查看国家维表",
        is_system: false,
        table_grants: [
          {
            table_fqn: "country_info",
            allowed_columns: ["country_code"],
            pii_columns: [],
            required_rls_columns: [],
            fixed_row_filters: [],
            allow_all_rows: true,
          },
        ],
      },
    ];

    vi.spyOn(api, "listAdminUsers").mockResolvedValue({
      items: [],
      total: 0,
      offset: 0,
      limit: 100,
    });
    vi.spyOn(api, "listAdminRoles").mockResolvedValue(roles);
    vi.spyOn(api, "getSemanticCatalog").mockResolvedValue({
      semantic_version: "1.0",
      tables: MOCK_TABLES,
      terms: [],
      metrics: [],
      rules: [],
      value_anchors: [],
      fewshots: [],
    });
    vi.spyOn(api, "listDatasources").mockResolvedValue([]);

    render(<UsersRolesPanel currentUser={MOCK_USER} onToast={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /角色与表列权限/ })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /角色与表列权限/ }));

    await waitFor(() => {
      expect(screen.getByText("选择角色查看授权 (2)")).toBeInTheDocument();
    });
    expect(screen.getByText("显示 1 / 1 张授权表")).toBeInTheDocument();
    expect(screen.getByText("Google 实时日表")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /国家字典专员/ }));
    expect(screen.getByText("国家码字典表")).toBeInTheDocument();
    expect(screen.getByText("仅查看国家维表")).toBeInTheDocument();
  });
});

describe("ChatPane empty state and catalog drawer", () => {
  it("opens searchable catalog drawer, inserts starter prompt, and handles newChatSeq focus/reset", async () => {
    const props = {
      user: MOCK_USER,
      turns: [],
      liveStream: null,
      pendingInterrupt: null,
      catalog: MOCK_CATALOG,
      userPreferences: [],
      selectedMode: "auto" as const,
      onModeChange: vi.fn(),
      canvasOpen: false,
      activeCanvasTurnId: null,
      onSendQuestion: vi.fn().mockResolvedValue(undefined),
      onCancelStream: vi.fn(),
      onResumeOutline: vi.fn().mockResolvedValue(undefined),
      onResumeAskUser: vi.fn().mockResolvedValue(undefined),
      onOpenReport: vi.fn(),
      onConfirmPreference: vi.fn().mockResolvedValue(undefined),
      onOpenPermissions: vi.fn(),
      newChatSeq: 1,
    };

    const { rerender } = render(<ChatPane {...props} />);

    fireEvent.click(screen.getByRole("button", { name: /浏览可查数据目录/ }));
    const dialog = screen.getByRole("dialog", { name: "可查数据目录" });
    expect(dialog).toBeInTheDocument();
    fireEvent.click(within(dialog).getByText("国家码字典表"));
    expect(screen.queryByRole("dialog", { name: "可查数据目录" })).not.toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveValue(
      "查看「国家码字典表」近 7 天核心数据趋势并生成图表",
    );

    // Re-open drawer, then increment newChatSeq -> drawer closes & composer focuses
    fireEvent.click(screen.getByRole("button", { name: /浏览可查数据目录/ }));
    expect(screen.getByRole("dialog", { name: "可查数据目录" })).toBeInTheDocument();

    rerender(<ChatPane {...props} newChatSeq={2} />);
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: "可查数据目录" })).not.toBeInTheDocument();
      expect(screen.getByRole("textbox")).toHaveFocus();
    });
  });
});

describe("SemanticCatalogPanel status controls", () => {
  it("supports one-click metric recertification and rule status toggling", async () => {
    vi.spyOn(api, "getSemanticCatalog").mockResolvedValue({
      semantic_version: "1.0",
      tables: MOCK_TABLES,
      metrics: [
        {
          id: "m1",
          name: "roas",
          display_name: "广告回报率 (ROAS)",
          description: "收入/消耗",
          synonyms: [],
          expression: "SUM(rev) / NULLIF(SUM(cost), 0)",
          additivity: "non_additive",
          unit: null,
          routes: [],
          domain: "realtime",
          status: "incompatible",
        },
      ],
      terms: [],
      rules: [
        {
          id: "rule1",
          rule_key: "no_mix_realtime",
          name: "禁止混用实时与离线表",
          description: "",
          rule_type: "general",
          rule_body: "实时表仅用于近7日。",
          applies_to_tables: [],
          applies_to_metrics: [],
          severity: "error",
          status: "active",
        },
      ],
      fewshots: [],
      value_anchors: [],
    });
    vi.spyOn(api, "listDatasources").mockResolvedValue([]);
    const certifyMetricSpy = vi
      .spyOn(api, "certifySemanticMetric")
      .mockResolvedValue({ status: "ok" });
    const upsertRuleSpy = vi.spyOn(api, "upsertSemanticRule").mockResolvedValue({
      id: "rule1",
      rule_key: "no_mix_realtime",
      name: "禁止混用实时与离线表",
      description: "",
      rule_type: "general",
      rule_body: "实时表仅用于近7日。",
      applies_to_tables: [],
      applies_to_metrics: [],
      severity: "error",
      status: "inactive",
    });

    render(<SemanticCatalogPanel onToast={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /认证指标/ })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: /认证指标/ }));

    expect(screen.getByText("冲突待复核")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新认证" }));
    await waitFor(() => {
      expect(certifyMetricSpy).toHaveBeenCalledWith("roas");
    });

    fireEvent.click(screen.getByRole("button", { name: /业务规则/ }));
    expect(screen.getByText("生效中")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "停用" }));
    await waitFor(() => {
      expect(upsertRuleSpy).toHaveBeenCalledWith(
        expect.objectContaining({ rule_key: "no_mix_realtime", status: "inactive" }),
      );
    });
  });
});

describe("AuditPanel trace spans expansion", () => {
  it("omits department column and expands Trace row to show spans_json step latencies", async () => {
    vi.spyOn(api, "listAdminSqlAudit").mockResolvedValue({
      items: [],
      total: 0,
      offset: 0,
      limit: 20,
    });
    vi.spyOn(api, "listAdminAuditTraces").mockResolvedValue({
      items: [
        {
          trace_id: "tr_span_1",
          session_id: "s1",
          user_id: "u1",
          dept_id: "",
          request_text: "查看美国区近7天花费",
          mode: "standard",
          status: "ok",
          error_code: null,
          total_tokens: 320,
          prompt_tokens: 220,
          completion_tokens: 100,
          latency_ms: 480,
          started_at: "2026-12-20T10:00:00Z",
          finished_at: "2026-12-20T10:00:00Z",
          spans_json: [
            {
              name: "agent.turn",
              span_id: "sp1",
              status: "ok",
              duration_ms: 475.4,
            },
            {
              name: "tool.run_warehouse_sql",
              span_id: "sp2",
              status: "error",
              error_code: "PARTITION_REQUIRED",
              duration_ms: 21.8,
            },
          ],
        },
      ],
      total: 1,
      offset: 0,
      limit: 20,
    });

    render(<AuditPanel />);
    fireEvent.click(screen.getByRole("button", { name: /全链路 Trace/ }));

    await waitFor(() => {
      expect(screen.getByText("查看美国区近7天花费")).toBeInTheDocument();
    });
    expect(screen.queryByRole("columnheader", { name: "部门" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "展开 (2)" }));
    expect(screen.getByText("agent.turn")).toBeInTheDocument();
    expect(screen.getByText("475.4ms")).toBeInTheDocument();
    expect(screen.getByText("tool.run_warehouse_sql")).toBeInTheDocument();
    expect(screen.getByText("PARTITION_REQUIRED")).toBeInTheDocument();
    expect(screen.getByText("21.8ms")).toBeInTheDocument();
  });
});

describe("DraftReviewModal affected metrics notice", () => {
  it("displays amber warning list of affected certified metrics after drifted commit", async () => {
    const preview: DraftPreviewResponse = {
      datasource_id: "ds_1",
      datasource_name: "doris_main",
      dialect: "doris",
      tables: [
        {
          table: MOCK_TABLES[0],
          sync_state: "drifted",
          existing_table_id: "t1",
          existing_status: "certified",
          added_columns: ["clicks"],
          removed_columns: ["old_col"],
        },
      ],
      anchors: [],
      sampling_circuit_opened: false,
      errors: [],
    };
    vi.spyOn(api, "draftCommitDatasource").mockResolvedValue({
      datasource_id: "ds_1",
      target_status: "certified",
      tables_committed: 1,
      columns_committed: 3,
      value_anchors_upserted: 0,
      drifted_tables: 1,
      affected_metrics: [
        {
          id: "m_roas",
          name: "roas",
          display_name: "广告回报率 (ROAS)",
          table_fqn: "ads_google_ads_realtime_daily",
        },
      ],
      warnings: ["检测到表结构漂移，已自动将 1 个依赖的已认证指标标为不兼容。"],
    });

    render(
      <DraftReviewModal
        preview={preview}
        onClose={vi.fn()}
        onCommitted={vi.fn()}
        onJumpToSemantic={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /确认入库/ }));
    await waitFor(() => {
      expect(screen.getByText(/受结构漂移影响的已认证指标/)).toBeInTheDocument();
    });
    expect(screen.getByText("广告回报率 (ROAS)")).toBeInTheDocument();
  });
});
