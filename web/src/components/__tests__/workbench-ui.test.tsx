import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";

// Vitest compiles TSX with classic React.createElement under Next.js tsconfig ("jsx": "preserve").
(globalThis as unknown as { React: typeof React }).React = React;
import { AdminConsole } from "@/components/AdminConsole";
import { ChartCard } from "@/components/ChartCard";
import { ChatPane, normalizePendingInterrupt } from "@/components/ChatPane";
import { MarkdownRenderer } from "@/components/MarkdownRenderer";
import { ReportCanvas } from "@/components/ReportCanvas";
import { WorkbenchSidebar } from "@/components/WorkbenchSidebar";
import { api } from "@/lib/api";
import type {
  AdminUserItem,
  AuthUser,
  ChatTurnRecord,
  ObjectRowsResponse,
  RolePolicyItem,
  UserPreferenceRecord,
} from "@/lib/types";

vi.mock("@/components/EChartCanvas", () => ({
  EChartCanvas: React.forwardRef(function MockEChartCanvas(
    props: { option: unknown; height?: number },
    ref: React.Ref<{ getPngDataUrl: () => string | null; resize: () => void }>,
  ) {
    React.useImperativeHandle(ref, () => ({
      getPngDataUrl: () => "data:image/png;base64,ZmFrZQ==",
      resize: () => undefined,
    }));
    return React.createElement("div", {
      "data-testid": "mock-echart",
      "data-has-option": Boolean(props.option),
    });
  }),
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const sampleUser: AuthUser = {
  id: "u-1",
  email: "analyst@company.com",
  display_name: "林悦",
  dept_id: "growth",
  requested_dept: "growth",
  apply_reason: "投放分析",
  is_admin: false,
  status: "active",
  roles: ["growth_analyst"],
  table_grants_summary: [
    {
      table_fqn: "analytics.fact_ads",
      allowed_columns: ["dt", "country", "spend", "roas"],
      pii_columns: ["user_email"],
      row_filters: [{ column: "country", op: "eq", values: ["US"] }],
    },
  ],
};

const sampleReportTurn: ChatTurnRecord = {
  id: "turn-101",
  session_id: "sess-1",
  turn_index: 1,
  trace_id: "trace-101",
  question: "查看美国区近两日 ROAS 表现",
  requested_mode: "deep",
  resolved_mode: "deep",
  status: "ok",
  summary_text: "美国区 ROAS 达到 3.42，整体投放效率稳健。",
  report_markdown:
    "## 核心结论\n\n美国区 2026-04-01 当日 ROAS 为 3.42，需关注渠道波动。<script>alert(1)</script>",
  is_report: true,
  report_title: "美国区 ROAS 深度报告 <script>alert(1)</script>",
  judge_status: "residual_warning",
  risk_banner: "近 2 天归因窗口尚未完全闭合，ROAS 数据可能存在小幅回补。",
  sql_events: [
    {
      tool_name: "run_warehouse_sql",
      engine: "doris",
      raw_sql: "SELECT dt, roas FROM analytics.fact_ads",
      executed_sql:
        "SELECT dt, roas FROM (SELECT * FROM analytics.fact_ads WHERE country = 'US') AS _rls",
      rls_applied: true,
      obj_id: "obj_1",
      row_count: 2,
      elapsed_ms: 48,
      upstream_ids: [],
      decision: "allowed",
    },
  ],
  chart_blocks: [
    {
      spec: {
        chart_type: "line",
        obj_id: "obj_1",
        title: "美国区每日 ROAS 趋势 <script>alert(2)</script>",
        encodings: { x: "dt", y: ["roas"] },
        note: "非可加比率指标",
      },
      eligible_chart_types: ["line", "bar", "table"],
    },
  ],
  provenance: [
    {
      token: "3.42",
      value: 3.42,
      source: "obj_1.roas[1]",
      obj_id: "obj_1",
      column: "roas",
    },
  ],
  proposed_preferences: [],
  active_obj_ids: ["obj_1"],
  latency_ms: 1450,
  created_at: "2026-04-01T10:00:00Z",
};

const snapshotRows: ObjectRowsResponse = {
  obj_id: "obj_1",
  columns: ["dt", "roas"],
  rows: [
    { dt: "2026-03-31", roas: 2.95 },
    { dt: "2026-04-01", roas: 3.42 },
  ],
  total_rows: 2,
  offset: 0,
  limit: 2000,
  is_snapshot: true,
  snapshot_created_at: "2026-04-01T10:00:00Z",
  truncated: false,
};

describe("Web Workbench UI components", () => {
  it("renders ReportCanvas risk banner, historical snapshot badge, 0ms chart switching, disabled reasons, provenance highlight, and zero XSS", async () => {
    const getRowsSpy = vi.spyOn(api, "getObjectRows").mockResolvedValue(snapshotRows);

    const { container } = render(
      <ReportCanvas
        turn={sampleReportTurn}
        fullscreen={false}
        onToggleFullscreen={() => undefined}
        onClose={() => undefined}
      />,
    );

    // Self-Judge amber banner
    expect(
      screen.getByText(/近 2 天归因窗口尚未完全闭合/),
    ).toBeInTheDocument();

    // Historical snapshot gentle badge after rows load
    await waitFor(() => {
      expect(screen.getByText(/历史快照 · 生成于 2026-04-01/)).toBeInTheDocument();
    });
    expect(getRowsSpy).toHaveBeenCalledTimes(1);

    // Zero <script> tags injected
    expect(container.querySelectorAll("script")).toHaveLength(0);

    // 0ms legal chart switch to bar -> zero extra backend calls
    const barBtn = screen.getByRole("button", { name: "柱状" });
    fireEvent.click(barBtn);
    expect(getRowsSpy).toHaveBeenCalledTimes(1);

    // Ineligible pie & stacked_bar are disabled with Chinese tooltip explanation
    const pieBtn = screen.getByRole("button", { name: "饼图" });
    expect(pieBtn).toBeDisabled();
    expect(pieBtn.getAttribute("title")).toMatch(/非可加|比率|饼图/);

    const stackedBtn = screen.getByRole("button", { name: "堆叠柱" });
    expect(stackedBtn).toBeDisabled();
    expect(stackedBtn.getAttribute("title")).toMatch(/堆叠/);

    // Clicking grounded provenance chip switches card to Data Table and highlights matching row
    const provChip = screen.getByRole("button", { name: "3.42" });
    fireEvent.click(provChip);

    await waitFor(() => {
      const highlightedRows = container.querySelectorAll('tr[data-highlighted="true"]');
      expect(highlightedRows).toHaveLength(1);
      expect(highlightedRows[0].textContent).toContain("2026-04-01");
      expect(highlightedRows[0].textContent).toContain("3.42");
    });
  });

  it("renders concise left-pane report card with expandable raw vs RLS SQL and HITL outline/ask_user interrupts", async () => {
    const onResumeOutline = vi.fn().mockResolvedValue(undefined);
    const onResumeAskUser = vi.fn().mockResolvedValue(undefined);
    const onOpenReport = vi.fn();

    const outlineInterrupt = normalizePendingInterrupt({
      kind: "outline_interrupt",
      payload: {
        outline: {
          objective: "拆解美国区 ROAS 波动原因",
          planned_steps: ["按渠道汇总花费与收入", "计算近 14 天 ROAS 趋势"],
          target_tables: ["analytics.fact_ads"],
          target_metrics: ["ROAS"],
          planned_charts: ["每日 ROAS 折线图"],
          caveats: ["含 2 天归因延迟"],
        },
      },
    });

    const { rerender } = render(
      <ChatPane
        user={sampleUser}
        turns={[sampleReportTurn]}
        liveStream={null}
        pendingInterrupt={outlineInterrupt}
        catalog={null}
        userPreferences={[]}
        selectedMode="deep"
        onModeChange={() => undefined}
        canvasOpen={true}
        activeCanvasTurnId={sampleReportTurn.id}
        onSendQuestion={vi.fn().mockResolvedValue(undefined)}
        onCancelStream={() => undefined}
        onResumeOutline={onResumeOutline}
        onResumeAskUser={onResumeAskUser}
        onOpenReport={onOpenReport}
        onConfirmPreference={vi.fn().mockResolvedValue(undefined)}
        onOpenPermissions={() => undefined}
      />,
    );

    // Concise left pane does NOT dump full markdown headings, shows open-canvas button
    expect(screen.getByText("在右侧画布查看完整报告")).toBeInTheDocument();
    fireEvent.click(screen.getByText("在右侧画布查看完整报告"));
    expect(onOpenReport).toHaveBeenCalledWith(sampleReportTurn);

    // Expand SQL transparency pill to compare Raw SQL vs RLS Rewritten SQL
    fireEvent.click(screen.getByText(/执行 1 条 SQL/));
    expect(screen.getByText("原始 SQL")).toBeInTheDocument();
    expect(screen.getByText("RLS 改写执行 SQL")).toBeInTheDocument();
    expect(screen.getByText(/WHERE country = 'US'/)).toBeInTheDocument();

    // Approve outline interrupt
    fireEvent.click(screen.getByRole("button", { name: "批准执行" }));
    expect(onResumeOutline).toHaveBeenCalledWith({ action: "approve" });

    // Switch to ask_user interrupt and click an option
    const askInterrupt = normalizePendingInterrupt({
      kind: "ask_user_interrupt",
      payload: {
        question: "请选择对比时间口径",
        options: ["近 7 天", "近 30 天"],
        reason: "问题未明确时间窗口",
      },
    });

    rerender(
      <ChatPane
        user={sampleUser}
        turns={[sampleReportTurn]}
        liveStream={null}
        pendingInterrupt={askInterrupt}
        catalog={null}
        userPreferences={[]}
        selectedMode="auto"
        onModeChange={() => undefined}
        canvasOpen={true}
        activeCanvasTurnId={sampleReportTurn.id}
        onSendQuestion={vi.fn().mockResolvedValue(undefined)}
        onCancelStream={() => undefined}
        onResumeOutline={onResumeOutline}
        onResumeAskUser={onResumeAskUser}
        onOpenReport={onOpenReport}
        onConfirmPreference={vi.fn().mockResolvedValue(undefined)}
        onOpenPermissions={() => undefined}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "近 7 天" }));
    expect(onResumeAskUser).toHaveBeenCalledWith({ answer: "近 7 天", cancelled: false });
  });

  it("hides admin link for non-admin users and shows it strictly for admins in WorkbenchSidebar", () => {
    const baseProps = {
      sessions: [],
      reports: [],
      activeSessionId: null,
      activeReportTurnId: null,
      preferences: null,
      collapsed: false,
      onToggleCollapse: () => undefined,
      onNewChat: () => undefined,
      onSelectSession: () => undefined,
      onDeleteSession: vi.fn().mockResolvedValue(undefined),
      onSelectReport: () => undefined,
      onConfirmPreference: vi.fn().mockResolvedValue(undefined),
      onDeactivatePreference: vi.fn().mockResolvedValue(undefined),
      onDeletePreference: vi.fn().mockResolvedValue(undefined),
      onLogout: vi.fn().mockResolvedValue(undefined),
      permissionsModalOpen: false,
      onPermissionsModalOpenChange: () => undefined,
    };

    const { rerender } = render(<WorkbenchSidebar user={sampleUser} {...baseProps} />);
    expect(screen.queryByRole("link", { name: /管理后台/ })).not.toBeInTheDocument();

    rerender(
      <WorkbenchSidebar user={{ ...sampleUser, is_admin: true }} {...baseProps} />,
    );
    expect(screen.getByRole("link", { name: /管理后台/ })).toHaveAttribute("href", "/admin");
  });

  it("renders 6-module AdminConsole for super-admin, switches to Users & Roles, and scopes department-admin view", async () => {
    const pendingUser: AdminUserItem = {
      id: "u-pending",
      email: "newbie@company.com",
      display_name: "陈晨",
      dept_id: "",
      requested_dept: "growth",
      apply_reason: "需要查询美国区投放数据",
      is_admin: false,
      status: "pending_approval",
      roles: [],
      role_ids: [],
      rls_scopes: [],
      created_at: "2026-04-01T08:00:00Z",
    };

    const rolesFixture: RolePolicyItem[] = [
      {
        id: "role-growth",
        role_key: "growth_analyst",
        display_name: "增长分析师",
        description: "可查询广告投放表，受国家行权限约束",
        is_system: true,
        table_grants: [
          {
            table_fqn: "analytics.fact_ads",
            allowed_columns: ["dt", "country", "spend", "roas"],
            pii_columns: ["user_email"],
            required_rls_columns: ["country"],
            fixed_row_filters: [],
            allow_all_rows: false,
          },
        ],
      },
    ];

    vi.spyOn(api, "listDatasources").mockResolvedValue([
      {
        id: "ds-1",
        name: "Doris 生产数仓",
        dialect: "doris",
        host: "127.0.0.1",
        port: 19030,
        username: "ro_analyst",
        database: "analytics",
        has_password: true,
        connect_timeout_sec: 10,
        query_timeout_sec: 30,
        exec_mem_limit_bytes: 2147483648,
        workload_group: null,
        max_partitions: 90,
        max_full_scan_rows: 1000000,
        is_active: true,
      },
    ]);
    vi.spyOn(api, "listAdminRoles").mockResolvedValue(rolesFixture);
    vi.spyOn(api, "listAdminUsers").mockResolvedValue({
      items: [pendingUser],
      total: 1,
      offset: 0,
      limit: 100,
    });
    vi.spyOn(api, "getSemanticCatalog").mockResolvedValue({
      semantic_version: "v1",
      tables: [],
      terms: [],
      metrics: [],
      rules: [],
      value_anchors: [],
      fewshots: [],
    });
    const approveSpy = vi.spyOn(api, "approveAdminUser").mockResolvedValue({
      ...pendingUser,
      status: "active",
      dept_id: "growth",
      roles: ["growth_analyst"],
    });

    const { unmount } = render(
      <AdminConsole
        currentUser={{ ...sampleUser, is_admin: true }}
        onLogout={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Doris 生产数仓")).toBeInTheDocument();
    });
    expect(screen.getByText(/127\.0\.0\.1:19030/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "用户与角色权限" }));
    await waitFor(() => {
      expect(screen.getByText("陈晨")).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole("button", { name: "配置权限" }));
    fireEvent.click(screen.getByLabelText(/增长分析师/));
    fireEvent.click(screen.getByRole("button", { name: "审批并保存" }));

    await waitFor(() => {
      expect(approveSpy).toHaveBeenCalledWith(
        "u-pending",
        expect.objectContaining({
          dept_id: "growth",
          role_ids: ["role-growth"],
        }),
      );
    });

    fireEvent.click(screen.getByRole("button", { name: /角色与表列权限/ }));
    expect(screen.getByText("analytics.fact_ads")).toBeInTheDocument();
    unmount();

    vi.spyOn(api, "listDepartmentMembers").mockResolvedValue([]);
    vi.spyOn(api, "listDepartmentInvitations").mockResolvedValue([]);
    vi.spyOn(api, "listDepartmentRoles").mockResolvedValue([]);
    vi.spyOn(api, "listDepartmentTableGrants").mockResolvedValue([]);
    render(
      <AdminConsole
        currentUser={{
          ...sampleUser,
          is_admin: false,
          managed_departments: [
            {
              dept_id: "growth",
              dept_key: "growth",
              display_name: "增长部",
              description: "",
              member_role: "owner",
              joined_at: "2026-12-20T00:00:00Z",
            },
          ],
        }}
        onLogout={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    expect(screen.getByText("DataPilot 部门管理台")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "数据源管理" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "模型配置" })).not.toBeInTheDocument();
  });

  it("rejects protocol-relative //evil.com and javascript: links in MarkdownRenderer while allowing https and relative paths (M1)", () => {
    const md = [
      "[恶意外链](//evil.com/phish)",
      "[脚本链接](javascript:alert(1))",
      "[合规外链](https://example.com/docs)",
      "[站内路径](/admin)",
    ].join(" | ");

    render(<MarkdownRenderer content={md} />);

    // Protocol-relative and javascript: links must NOT render as clickable <a> tags
    expect(screen.queryByRole("link", { name: "恶意外链" })).not.toBeInTheDocument();
    expect(screen.getByText("恶意外链")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "脚本链接" })).not.toBeInTheDocument();

    // Safe https and single-slash relative links remain clickable
    expect(screen.getByRole("link", { name: "合规外链" })).toHaveAttribute(
      "href",
      "https://example.com/docs",
    );
    expect(screen.getByRole("link", { name: "站内路径" })).toHaveAttribute("href", "/admin");
  });

  it("reflects live userPreferences status for persisted object proposed_preferences after reload (M4)", () => {
    const staleProposedObj: UserPreferenceRecord = {
      id: "pref-live-1",
      scope: "user",
      owner_id: "u-1",
      preference_key: "display.currency",
      preference_value: "USD",
      description: "默认按美元展示花费",
      status: "proposed",
      superseded_by: null,
      created_at: "2026-04-01T08:00:00Z",
      confirmed_at: null,
      last_used_at: "2026-04-01T08:00:00Z",
      updated_at: "2026-04-01T08:00:00Z",
    };

    const dormantObj: UserPreferenceRecord = {
      ...staleProposedObj,
      id: "pref-live-2",
      preference_key: "format.decimals",
      preference_value: 2,
      description: "保留两位小数",
      status: "proposed",
    };

    const turnWithProposals: ChatTurnRecord = {
      ...sampleReportTurn,
      id: "turn-prop-1",
      proposed_preferences: [staleProposedObj, dormantObj],
    };

    const livePreferences: UserPreferenceRecord[] = [
      { ...staleProposedObj, status: "active", confirmed_at: "2026-04-01T08:05:00Z" },
      { ...dormantObj, status: "dormant" },
    ];

    render(
      <ChatPane
        user={sampleUser}
        turns={[turnWithProposals]}
        liveStream={null}
        pendingInterrupt={null}
        catalog={null}
        userPreferences={livePreferences}
        selectedMode="auto"
        onModeChange={() => undefined}
        canvasOpen={false}
        activeCanvasTurnId={null}
        onSendQuestion={vi.fn().mockResolvedValue(undefined)}
        onCancelStream={() => undefined}
        onResumeOutline={vi.fn().mockResolvedValue(undefined)}
        onResumeAskUser={vi.fn().mockResolvedValue(undefined)}
        onOpenReport={() => undefined}
        onConfirmPreference={vi.fn().mockResolvedValue(undefined)}
        onOpenPermissions={() => undefined}
      />,
    );

    expect(screen.getByText("已记住")).toBeInTheDocument();
    expect(screen.getByText("已停用")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认记住" })).not.toBeInTheDocument();
  });

  it("switches ChartCard from table back to first non-table chart on 图表视图 click and disables 图表视图 when table-only (L5)", () => {
    const { rerender } = render(
      <ChartCard
        block={sampleReportTurn.chart_blocks[0]}
        dataset={snapshotRows}
        loading={false}
        error={null}
        highlightEntry={null}
        highlightNonce={0}
        onClearHighlight={() => undefined}
      />,
    );

    // Switch via 0ms switcher to "表格" (sets activeChartType = "table")
    fireEvent.click(screen.getByRole("button", { name: "表格" }));
    expect(screen.queryByTestId("mock-echart")).not.toBeInTheDocument();

    // Clicking "图表视图" switches activeChartType back to first non-table eligible chart ("line")
    const chartViewBtn = screen.getByRole("button", { name: "图表视图" });
    expect(chartViewBtn).not.toBeDisabled();
    fireEvent.click(chartViewBtn);
    expect(screen.getByTestId("mock-echart")).toBeInTheDocument();

    // When only "table" is eligible, "图表视图" button is disabled
    rerender(
      <ChartCard
        block={{
          spec: {
            chart_type: "table",
            obj_id: "obj_tbl_only",
            title: "仅表格明细",
            encodings: { x: null, y: [] },
          },
          eligible_chart_types: ["table"],
        }}
        dataset={snapshotRows}
        loading={false}
        error={null}
        highlightEntry={null}
        highlightNonce={0}
        onClearHighlight={() => undefined}
      />,
    );
    expect(screen.getByRole("button", { name: "图表视图" })).toBeDisabled();
  });
});
