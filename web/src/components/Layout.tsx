import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  BookOpen,
  Calculator,
  Database,
  GitFork,
  KeyRound,
  Layers,
  Rocket,
  Sparkles,
  TableProperties,
  UserCheck,
} from "lucide-react";
import {
  api,
  ApiError,
  getStoredActor,
  getStoredToken,
  setStoredActor,
  setStoredToken,
  setUnauthorizedHandler,
} from "@/lib/api";
import type { DomainSummary } from "@/lib/types";
import { cn } from "@/lib/utils";
import { AlertBanner, Badge, Button, Input, Modal } from "./ui/primitives";

interface ToastMessage {
  id: number;
  tone: "emerald" | "rose" | "amber" | "indigo";
  text: string;
  issues?: string[];
}

interface GovernanceContextValue {
  domains: DomainSummary[];
  selectedDomainCode: string;
  selectedDomain: DomainSummary | null;
  setSelectedDomainCode: (code: string) => void;
  actor: string;
  setActor: (actor: string) => void;
  notify: (tone: ToastMessage["tone"], text: string, issues?: string[]) => void;
  notifyError: (err: unknown, fallback?: string) => void;
  openTokenModal: () => void;
}

const GovernanceContext = createContext<GovernanceContextValue | null>(null);

export function useGovernance(): GovernanceContextValue {
  const ctx = useContext(GovernanceContext);
  if (!ctx) {
    throw new Error("useGovernance must be used inside Layout");
  }
  return ctx;
}

const WIZARD_STEPS = [
  { to: "/domains", step: 1, label: "模块与数据源", icon: Layers },
  { to: "/tables", step: 2, label: "表与字段同步", icon: TableProperties },
  { to: "/joins", step: 3, label: "表间关联路网", icon: GitFork },
  { to: "/metrics", step: 4, label: "指标配置卡片", icon: Calculator },
  { to: "/rules", step: 5, label: "规则·编码·案例", icon: BookOpen },
  { to: "/publish", step: 6, label: "体检发布与演练", icon: Rocket },
] as const;

export function Layout({ children }: { children?: ReactNode }) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [selectedDomainCode, setSelectedDomainCode] = useState<string>(
    () => localStorage.getItem("datapilot_selected_domain") || "",
  );
  const [actor, setActorState] = useState<string>(() => getStoredActor());
  const [tokenModalOpen, setTokenModalOpen] = useState(false);
  const [tokenInput, setTokenInput] = useState(() => getStoredToken());
  const [toast, setToast] = useState<ToastMessage | null>(null);

  const notify = useCallback(
    (tone: ToastMessage["tone"], text: string, issues?: string[]) => {
      setToast({ id: Date.now(), tone, text, issues });
    },
    [],
  );

  const notifyError = useCallback(
    (err: unknown, fallback = "操作失败") => {
      if (err instanceof ApiError) {
        notify("rose", err.message, err.issues);
      } else if (err instanceof Error) {
        notify("rose", err.message || fallback);
      } else {
        notify("rose", fallback);
      }
    },
    [notify],
  );

  useEffect(() => {
    setUnauthorizedHandler(() => setTokenModalOpen(true));
  }, []);

  useEffect(() => {
    if (!toast) return;
    const timer = window.setTimeout(() => setToast(null), 5500);
    return () => window.clearTimeout(timer);
  }, [toast]);

  const healthQuery = useQuery({
    queryKey: ["health"],
    queryFn: api.health,
    retry: false,
  });

  const domainsQuery = useQuery({
    queryKey: ["domains"],
    queryFn: api.listDomains,
    retry: false,
  });

  const domains = domainsQuery.data ?? [];

  useEffect(() => {
    if (domains.length === 0) return;
    const exists = domains.some((d) => d.code === selectedDomainCode);
    if (!exists) {
      const firstCode = domains[0].code;
      setSelectedDomainCode(firstCode);
      localStorage.setItem("datapilot_selected_domain", firstCode);
    }
  }, [domains, selectedDomainCode]);

  const handleSelectDomain = useCallback((code: string) => {
    setSelectedDomainCode(code);
    localStorage.setItem("datapilot_selected_domain", code);
  }, []);

  const handleActorChange = useCallback((val: string) => {
    setActorState(val);
    setStoredActor(val);
  }, []);

  const handleSaveToken = () => {
    setStoredToken(tokenInput);
    setTokenModalOpen(false);
    void queryClient.invalidateQueries();
    notify("indigo", "访问令牌已保存，正在刷新数据");
  };

  const selectedDomain = useMemo(
    () => domains.find((d) => d.code === selectedDomainCode) ?? null,
    [domains, selectedDomainCode],
  );
  const totalOpenDrifts = useMemo(
    () => domains.reduce((acc, d) => acc + d.open_drift_count, 0),
    [domains],
  );

  const ctxValue: GovernanceContextValue = useMemo(
    () => ({
      domains,
      selectedDomainCode,
      selectedDomain,
      setSelectedDomainCode: handleSelectDomain,
      actor,
      setActor: handleActorChange,
      notify,
      notifyError,
      openTokenModal: () => setTokenModalOpen(true),
    }),
    [domains, selectedDomainCode, selectedDomain, handleSelectDomain, actor, handleActorChange, notify, notifyError],
  );

  return (
    <GovernanceContext.Provider value={ctxValue}>
      <div className="min-h-screen bg-slate-50 text-slate-900">
        <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur">
          <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-5 py-3">
            <div className="flex items-center gap-3">
              <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-indigo-600 text-white shadow-xs">
                <Database className="h-5 w-5" />
              </div>
              <div>
                <div className="text-sm font-semibold tracking-tight text-slate-900">
                  DataPilot
                </div>
                <div className="text-xs text-slate-500">
                  数仓元数据 · 口径版本包 · SQL 护栏演练
                </div>
              </div>
              <div className="ml-2 inline-flex items-center rounded-lg border border-slate-200 bg-slate-100/80 p-0.5">
                <NavLink
                  to="/workbench"
                  className="inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium text-slate-600 transition-colors hover:text-slate-900"
                >
                  <Sparkles className="h-3.5 w-3.5" />
                  <span>智能问数工作台</span>
                </NavLink>
                <span className="inline-flex items-center gap-1.5 rounded-md bg-white px-2.5 py-1 text-xs font-semibold text-indigo-700 shadow-2xs">
                  <Database className="h-3.5 w-3.5" />
                  <span>语义治理台</span>
                </span>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2.5">
              <div className="flex items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1">
                <span className="text-xs text-slate-500">当前模块</span>
                <select
                  aria-label="当前模块"
                  value={selectedDomainCode}
                  onChange={(e) => handleSelectDomain(e.target.value)}
                  className="bg-transparent text-xs font-semibold text-slate-900 focus:outline-none"
                >
                  {domains.length === 0 && <option value="">暂无模块</option>}
                  {domains.map((dom) => (
                    <option key={dom.code} value={dom.code}>
                      {dom.name} ({dom.code})
                    </option>
                  ))}
                </select>
                {selectedDomain && (
                  <Badge tone={selectedDomain.active_version ? "emerald" : "amber"}>
                    {selectedDomain.active_version ? `v${selectedDomain.active_version}` : "未发布"}
                  </Badge>
                )}
              </div>

              <div className="flex items-center gap-1.5 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1">
                <UserCheck className="h-3.5 w-3.5 text-slate-500" />
                <span className="text-xs text-slate-500">署名</span>
                <input
                  aria-label="操作人署名"
                  value={actor}
                  onChange={(e) => handleActorChange(e.target.value)}
                  className="w-24 bg-transparent text-xs font-medium text-slate-900 focus:outline-none"
                  placeholder="操作人"
                />
              </div>

              <button
                type="button"
                onClick={() => navigate("/domains")}
                className={cn(
                  "inline-flex cursor-pointer items-center gap-1 rounded-full border px-2.5 py-1 text-xs font-medium transition-colors",
                  totalOpenDrifts > 0
                    ? "border-rose-200 bg-rose-50 text-rose-700 hover:bg-rose-100"
                    : "border-emerald-200 bg-emerald-50 text-emerald-700",
                )}
              >
                <AlertTriangle className="h-3.5 w-3.5" />
                <span>漂移红灯 {totalOpenDrifts}</span>
              </button>

              <Button
                variant="outline"
                size="sm"
                onClick={() => setTokenModalOpen(true)}
                title="配置治理访问令牌"
              >
                <KeyRound className="h-3.5 w-3.5" />
                <span>
                  {healthQuery.data?.auth_mode === "dev_anonymous" ? "开发免密" : "访问令牌"}
                </span>
              </Button>
            </div>
          </div>

          <nav className="border-t border-slate-100 bg-slate-50/70">
            <div className="mx-auto flex max-w-7xl gap-1 overflow-x-auto px-5 py-2">
              {WIZARD_STEPS.map(({ to, step, label, icon: Icon }) => (
                <NavLink
                  key={to}
                  to={to}
                  className={({ isActive }) =>
                    cn(
                      "inline-flex shrink-0 items-center gap-2 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors",
                      isActive
                        ? "bg-indigo-600 text-white shadow-xs"
                        : "text-slate-600 hover:bg-white hover:text-slate-900",
                    )
                  }
                >
                  <span className="inline-flex h-4 w-4 items-center justify-center rounded-full bg-black/10 text-[10px] font-bold">
                    {step}
                  </span>
                  <Icon className="h-3.5 w-3.5" />
                  <span>{label}</span>
                </NavLink>
              ))}
            </div>
          </nav>
        </header>

        <main className="mx-auto max-w-7xl space-y-5 px-5 py-6">
          {healthQuery.data?.auth_mode === "unconfigured" && (
            <AlertBanner
              tone="amber"
              title="后端尚未配置治理访问令牌（DATAPILOT_ADMIN_TOKEN），已按默认安全策略拒绝请求。请在后端环境变量配置令牌，或在本地开发开启 DATAPILOT_DEV_ALLOW_ANONYMOUS=true。"
            />
          )}

          {toast && <AlertBanner tone={toast.tone} title={toast.text} issues={toast.issues} />}

          {children ?? <Outlet />}
        </main>

        <Modal
          open={tokenModalOpen}
          title="治理后台访问令牌"
          onClose={() => setTokenModalOpen(false)}
          maxWidth="max-w-md"
        >
          <div className="space-y-4">
            <p className="text-xs text-slate-600">
              请输入后端配置的 <code className="rounded bg-slate-100 px-1">DATAPILOT_ADMIN_TOKEN</code>
              。令牌仅保存在当前浏览器会话（sessionStorage）中，关闭标签页自动清除。
            </p>
            <Input
              type="password"
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder="输入 Bearer Token"
            />
            <div className="flex justify-end gap-2">
              <Button variant="outline" onClick={() => setTokenModalOpen(false)}>
                取消
              </Button>
              <Button onClick={handleSaveToken}>保存并解锁</Button>
            </div>
          </div>
        </Modal>
      </div>
    </GovernanceContext.Provider>
  );
}
