// @vitest-environment jsdom
import "@testing-library/jest-dom/vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { JudgeReviewBanner } from "./JudgeReviewBanner";

afterEach(() => {
  cleanup();
});

describe("JudgeReviewBanner", () => {
  it("renders nothing when review is null or undefined", () => {
    const { container } = render(<JudgeReviewBanner review={null} />);
    expect(container.firstChild).toBeNull();
  });

  it("renders pass banner collapsed by default and expands details on click", async () => {
    const user = userEvent.setup();
    render(
      <JudgeReviewBanner
        review={{
          status: "pass",
          model: "judge-v1",
          issues: [],
          revised: false,
          revision_steps: 0,
          summary: "口径与 SQL 证据完全一致",
        }}
      />,
    );

    expect(screen.getByText("独立审稿通过")).toBeInTheDocument();
    expect(screen.queryByText("口径与 SQL 证据完全一致")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /详情/ }));
    expect(screen.getByText("口径与 SQL 证据完全一致")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /收起/ }));
    expect(screen.queryByText("口径与 SQL 证据完全一致")).not.toBeInTheDocument();
  });

  it("renders revise banner with step count and high-severity issue details", async () => {
    const user = userEvent.setup();
    render(
      <JudgeReviewBanner
        review={{
          status: "revise",
          issues: [
            {
              category: "filter_omission",
              severity: "high",
              finding: "漏掉了国家维度过滤",
              suggestion: "补充 country_code = 'US'",
            },
          ],
          revised: true,
          revision_steps: 3,
          summary: "已重新查数并替换图表",
        }}
      />,
    );

    expect(screen.getByText("已按独立审稿修正（3 步）")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /详情/ }));
    expect(screen.getByText(/漏掉了国家维度过滤/)).toBeInTheDocument();
    expect(screen.getByText(/补充 country_code = 'US'/)).toBeInTheDocument();
  });

  it("auto-expands caveat_only and degraded banners with actionable diagnostics", () => {
    const { rerender } = render(
      <JudgeReviewBanner
        review={{
          status: "caveat_only",
          issues: [
            {
              category: "maturity_caveat",
              severity: "medium",
              finding: "最近 6 日 ROAS 尚在归因窗口期",
            },
          ],
          revised: false,
          revision_steps: 0,
          summary: "数据口径正确，请留意归因延迟",
        }}
      />,
    );

    expect(screen.getByText("独立审稿复核提示（1 项）")).toBeInTheDocument();
    expect(screen.getByText(/最近 6 日 ROAS 尚在归因窗口期/)).toBeInTheDocument();

    rerender(
      <JudgeReviewBanner
        review={{
          status: "degraded",
          issues: [],
          revised: false,
          revision_steps: 0,
          summary: "",
          error_message: "upstream judge timeout",
        }}
      />,
    );

    expect(screen.getByText("独立审稿未完成（已保留 0-Token 核查报告）")).toBeInTheDocument();
    expect(screen.getByText(/upstream judge timeout/)).toBeInTheDocument();
  });
});
