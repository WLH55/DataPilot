import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";

// Vitest compiles TSX with classic React.createElement under Next.js tsconfig ("jsx": "preserve").
(globalThis as unknown as { React: typeof React }).React = React;
import { AdminConsole } from "@/components/AdminConsole";
import { ChartCard } from "@/components/ChartCard";
import { ChatPane } from "@/components/ChatPane";
import { MarkdownRenderer } from "@/components/MarkdownRenderer";
import { ReportCanvas } from "@/components/ReportCanvas";
import { WorkbenchSidebar } from "@/components/WorkbenchSidebar";
import { api, ApiError } from "@/lib/api";
import type {
  AdminUserItem,
  AuthUser,
  ChatTurnRecord,
  ObjectRowsResponse,
  RolePolicyItem,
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
  dept_id: "",
  requested_dept: "",
  apply_reason: "",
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
  status: "ok",
  summary_text: "美国区 ROAS 达到 3.42，整体投放效率稳健。",
  report_markdown:
    "## 核心结论\n\n美国区 2026-04-01 当日 ROAS 为 3.42，需关注渠道波动。<script>alert(1)</script>",
  report_title: "美国区 ROAS 分析 <script>alert(1)</script>",
  is_report: true,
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
  active_obj_ids: ["obj_1"],
  latency_ms: 1450,
  created_at: "2026-04-01T10:00:00Z",
};

const liveRows: ObjectRowsResponse = {
  obj_id: "obj_1",
  columns: ["dt", "roas"],
  rows: [
    { dt: "2026-03-31", roas: 2.95 },
    { dt: "2026-04-01", roas: 3.42 },
  ],
  total_rows: 2,
  offset: 0,
  limit: 2000,
  truncated: false,
};

describe("Web Workbench UI components", () => {
  it("renders simplified ReportCanvas with 0ms chart switching, disabled reasons, and zero XSS", async () => {
    const getRowsSpy = vi.spyOn(api, "getObjectRows").mockResolvedValue(liveRows);

    const { container } = render(
      <ReportCanvas
        turn={sampleReportTurn}
        fullscreen={false}
        onToggleFullscreen={() => undefined}
        onClose={() => undefined}
      />,
    );

    await waitFor(() => {
      expect(getRowsSpy).toHaveBeenCalledTimes(1);
    });

    // Zero <script> tags injected and removed widgets stay absent
    expect(container.querySelectorAll("script")).toHaveLength(0);
    expect(screen.queryByText(/历史快照/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /导出/ })).not.toBeInTheDocument();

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
  });

  it("shows expired hint when object rows endpoint returns HTTP 410 OBJECT_EXPIRED", async () => {
    vi.spyOn(api, "getObjectRows").mockRejectedValue(
      new ApiError(410, "OBJECT_EXPIRED", "Object expired"),
    );

    render(
      <ReportCanvas
        turn={sampleReportTurn}
        fullscreen={false}
        onToggleFullscreen={() => undefined}
        onClose={() => undefined}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("数据已过期，请重新提问")).toBeInTheDocument();
    });
  });

  it("renders concise left-pane chart card with expandable raw vs RLS SQL and no mode/HITL/preference controls", () => {
    const onOpenReport = vi.fn();

    render(
      <ChatPane
        user={sampleUser}
        turns={[sampleReportTurn]}
        liveStream={null}
        catalog={null}
        canvasOpen={true}
        activeCanvasTurnId={sampleReportTurn.id}
        onSendQuestion={vi.fn().mockResolvedValue(undefined)}
        onCancelStream={() => undefined}
        onOpenReport={onOpenReport}
        onOpenPermissions={() => undefined}
      />,
    );

    // Removed controls stay absent
    expect(screen.queryByRole("button", { name: "深度分析" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "批准执行" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "确认记住" })).not.toBeInTheDocument();

    // Opens canvas from left pane
    const openBtn = screen.getByText("在右侧画布查看图表");
    fireEvent.click(openBtn);
    expect(onOpenReport).toHaveBeenCalledWith(sampleReportTurn);

    // Expand SQL transparency pill to compare Raw SQL vs RLS Rewritten SQL
    fireEvent.click(screen.getByText(/执行 1 条 SQL/));
    expect(screen.getByText("原始 SQL")).toBeInTheDocument();
    expect(screen.getByText("RLS 改写执行 SQL")).toBeInTheDocument();
    expect(screen.getByText(/WHERE country = 'US'/)).toBeInTheDocument();
  });

  it("hides admin link for non-admin users and removes My Reports / Preferences from WorkbenchSidebar", () => {
    const baseProps = {
      sessions: [],
      activeSessionId: null,
      collapsed: false,
      onToggleCollapse: () => undefined,
      onNewChat: () => undefined,
      onSelectSession: () => undefined,
      onDeleteSession: vi.fn().mockResolvedValue(undefined),
      onLogout: vi.fn().mockResolvedValue(undefined),
      permissionsModalOpen: false,
      onPermissionsModalOpenChange: () => undefined,
    };

    const { rerender } = render(<WorkbenchSidebar user={sampleUser} {...baseProps} />);
    expect(screen.queryByRole("link", { name: /管理后台/ })).not.toBeInTheDocument();
    expect(screen.queryByText(/我的报告/)).not.toBeInTheDocument();
    expect(screen.queryByText(/长期偏好/)).not.toBeInTheDocument();

    rerender(
      <WorkbenchSidebar user={{ ...sampleUser, is_admin: true }} {...baseProps} />,
    );
    expect(screen.getByRole("link", { name: /管理后台/ })).toHaveAttribute("href", "/admin");
  });

  it("renders 5-module AdminConsole for super-admin and configures Users & Roles", async () => {
    const activeUser: AdminUserItem = {
      id: "u-analyst",
      email: "newbie@company.com",
      display_name: "陈晨",
      dept_id: "",
      requested_dept: "",
      apply_reason: "",
      is_admin: false,
      status: "active",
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
      items: [activeUser],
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
    const updateSpy = vi.spyOn(api, "updateAdminUserPermissions").mockResolvedValue({
      ...activeUser,
      roles: ["growth_analyst"],
    });

    render(
      <AdminConsole
        currentUser={{ ...sampleUser, is_admin: true }}
        onLogout={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    expect(screen.queryByRole("button", { name: "部门与邀请" })).not.toBeInTheDocument();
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
    fireEvent.click(screen.getByRole("button", { name: "保存权限" }));

    await waitFor(() => {
      expect(updateSpy).toHaveBeenCalledWith(
        "u-analyst",
        expect.objectContaining({
          role_ids: ["role-growth"],
        }),
      );
    });

    fireEvent.click(screen.getByRole("button", { name: /角色与表列权限/ }));
    expect(screen.getByText("analytics.fact_ads")).toBeInTheDocument();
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

  it("switches ChartCard from table back to first non-table chart on 图表视图 click and disables 图表视图 when table-only (L5)", () => {
    const { rerender } = render(
      <ChartCard
        block={sampleReportTurn.chart_blocks[0]}
        dataset={liveRows}
        loading={false}
        error={null}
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
        dataset={liveRows}
        loading={false}
        error={null}
      />,
    );
    expect(screen.getByRole("button", { name: "图表视图" })).toBeDisabled();
  });
});
