import { useEffect, useState } from "react";
import { EntryRequestsPanel } from "@/components/knowledge/EntryRequestsPanel";
import { Link } from "@tanstack/react-router";

import { ArrowLeft, LogIn, LogOut, Mail, RefreshCw, Send, ShieldCheck, Users } from "lucide-react";
import { passwordMinLength } from "@/components/account/PasswordField";
import { AppShell } from "@/components/layout/AppShell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

import { adminApi } from "@/services/admin-api";

import { Metric, Notice } from "./shared";
import { ConfirmDialog } from "./ConfirmDialog";
import { ResultDialog } from "./ResultDialog";

import { useReviewController } from "./useReviewController";
import { buildReviewViewModel } from "./review-view-model";
import { OperationsPanel } from "./OperationsPanel";
import { ProductionReadinessPanel } from "./ProductionReadinessPanel";
import { ClaimEntityAuditPanel } from "./ClaimEntityAuditPanel";
import { SpecUpdatesPanel } from "./SpecUpdatesPanel";
import { RelationAuditPanel } from "./RelationAuditPanel";
import { QualityPanel } from "./QualityPanel";
import { IntegrationsPanel } from "./IntegrationsPanel";
import { ReviewRiskPanel } from "./ReviewRiskPanel";
import { ReviewQueuePanel } from "./ReviewQueuePanel";
import { SourcesPanel } from "./SourcesPanel";
import { CatalogPanel } from "./CatalogPanel";
import { EntityEditorPanel } from "./EntityEditorPanel";

function AccountLink() {
  return (
    <Button asChild variant="outline">
      <Link to="/account">
        <ArrowLeft />
        返回个人账户
      </Link>
    </Button>
  );
}

export function ReviewWorkspace() {
  const controller = useReviewController();
  const {
    token,
    user,
    workspace,
    sessionChecking,
    error,
    busy,
    operationMessage,
    setOperationMessage,
    setError,
    confirmPrompt,
    setConfirmPrompt,
    operationsError,
    login,
    logout,
    retryWorkspace,
    run,
    retryOutbox,
  } = controller;
  const [releaseView, openReleases] = useState(0);
  const [releaseCount, setReleaseCount] = useState<number | null>(null);
  useEffect(() => {
    let active = true;
    if (token && user && workspace)
      void adminApi
        .entryRequests(token, 0, "all", "", "open-release")
        .then((page) => {
          if (active) setReleaseCount(page.total);
        })
        .catch(() => {
          if (active) setReleaseCount(null);
        });
    return () => {
      active = false;
    };
  }, [token, user, workspace]);
  if (!adminApi.configured) {
    return (
      <AppShell>
        <Notice title="当前页面未配置审核服务" detail="请从 AI Radar 的发布版本打开审核工作台。" />
      </AppShell>
    );
  }

  if (sessionChecking && !user) {
    return (
      <AppShell>
        <main className="mx-auto flex min-h-[calc(100vh-3.5rem)] max-w-md items-center px-4">
          <section className="paper-card w-full space-y-4 p-6 text-center">
            <RefreshCw className="mx-auto h-6 w-6 animate-spin text-signal" />
            <div>
              <h1 className="font-serif text-2xl font-semibold">正在恢复登录状态</h1>
              <p className="mt-2 text-sm text-muted-foreground">正在验证当前账户。</p>
            </div>
          </section>
        </main>
      </AppShell>
    );
  }

  if (!user && token) {
    const retrying = !error;
    return (
      <AppShell>
        <main className="mx-auto max-w-md space-y-4 px-4 py-10">
          <Notice
            title={retrying ? "正在恢复账户" : "暂时无法恢复账户"}
            detail={error || "正在验证当前账户。"}
            destructive={!retrying}
          />
          <div className="account-actions">
            <Button disabled={retrying} onClick={() => void retryWorkspace()}>
              <RefreshCw aria-hidden="true" />
              {retrying ? "正在重试…" : "重试加载"}
            </Button>
            <AccountLink />
            <Button variant="outline" onClick={logout}>
              <LogOut aria-hidden="true" />
              退出登录
            </Button>
          </div>
        </main>
      </AppShell>
    );
  }

  if (!user) {
    return (
      <AppShell>
        <main className="mx-auto flex min-h-[calc(100vh-3.5rem)] max-w-md items-center px-4">
          <form method="post" className="paper-card w-full space-y-5 p-6" onSubmit={login}>
            <div>
              <div className="flex items-center gap-2 text-signal">
                <ShieldCheck className="h-5 w-5" />
                <span className="text-xs font-medium uppercase tracking-widest">
                  Protected workspace
                </span>
              </div>
              <h1 className="mt-2 font-serif text-3xl font-semibold">审核后台登录</h1>
              <p className="mt-2 text-sm text-muted-foreground">
                使用 reviewer 或 admin 账户。同一标签页内登录保持 8
                小时；关闭这个标签后需要重新登录。
              </p>
            </div>
            <Input
              name="email"
              type="email"
              autoComplete="username"
              placeholder="admin@example.com"
              required
            />
            <Input
              name="password"
              type="password"
              autoComplete="current-password"
              placeholder="密码"
              minLength={passwordMinLength}
              maxLength={256}
              required
            />
            {error && <p className="text-sm text-destructive">{error}</p>}
            <Button className="w-full" disabled={busy}>
              <LogIn aria-hidden="true" />
              {busy ? "正在登录…" : "登录"}
            </Button>
          </form>
        </main>
      </AppShell>
    );
  }

  if (user.role === "viewer") {
    return (
      <AppShell>
        <main className="mx-auto max-w-md space-y-4 px-4 py-10">
          <Notice title="当前账户没有审核权限" detail="审核员和管理员可以使用审核工作台。" />
          <AccountLink />
        </main>
      </AppShell>
    );
  }

  if (!workspace) {
    const loadingQueue = busy || !error;
    return (
      <AppShell>
        <main className="mx-auto flex min-h-[calc(100vh-3.5rem)] max-w-md items-center px-4">
          <section className="paper-card w-full space-y-4 p-6 text-center">
            <RefreshCw
              className={`mx-auto h-6 w-6 text-signal ${loadingQueue ? "animate-spin" : ""}`}
            />
            <div>
              <h1 className="font-serif text-2xl font-semibold">
                {loadingQueue ? "登录成功，正在加载审核工作区" : "审核队列暂时无法加载"}
              </h1>
              <p className="mt-2 text-sm text-muted-foreground">
                {loadingQueue ? "正在读取待审核资料。" : "请重试加载。"}
              </p>
            </div>
            {error && <p className="text-sm text-destructive">{error}</p>}
            <div className="flex flex-wrap justify-center gap-3">
              {user.role === "admin" && (
                <Button asChild variant="outline">
                  <Link to="/admin/users">
                    <Users aria-hidden="true" />
                    用户管理
                  </Link>
                </Button>
              )}
              {!loadingQueue && (
                <Button onClick={() => void retryWorkspace()}>
                  <RefreshCw />
                  重试加载
                </Button>
              )}
              <AccountLink />
              <Button variant="outline" onClick={logout}>
                <LogOut />
                退出登录
              </Button>
            </div>
          </section>
        </main>
      </AppShell>
    );
  }

  const context = buildReviewViewModel(controller, workspace, user);
  const { pendingQueue, section, setSection } = context;
  const sections = [
    ["queue", "审核队列"],
    ["sources", "信源采集"],
    ["requests", "知识维护请求"],
    ...(user.role === "admin"
      ? [
          ["editor", "条目编辑"],
          ["catalog", "关系与时间线"],
        ]
      : []),
    ["specs", "规格更新"],
    ["audit", "关联审计"],
    ["quality", "数据质量"],
    ["operations", "运行状态"],
  ];

  return (
    <AppShell>
      <main className="review-workspace mx-auto max-w-7xl space-y-3 px-4 py-5 md:px-6">
        <header className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <div className="text-xs font-medium uppercase tracking-widest text-signal">
              Live API
            </div>
            <h1 className="mt-1 font-serif text-3xl font-semibold">审核工作台</h1>
            <p className="mt-2 text-sm text-muted-foreground">
              {user.email} · {user.role}
            </p>
            {workspace.build && (
              <p className="mt-1 text-xs text-muted-foreground">
                发布 {workspace.build.release} · 构建{" "}
                <span className="font-mono">{workspace.build.buildCommit.slice(0, 12)}</span> · 迁移{" "}
                <span className="font-mono">{workspace.build.schemaRevision}</span>
              </p>
            )}
          </div>
          <div className="account-actions">
            {user.role === "admin" && (
              <>
                <Button variant="outline" onClick={() => run("digest")} disabled={busy}>
                  <Mail />
                  生成摘要
                </Button>
                <Button variant="outline" onClick={() => run("delivery")} disabled={busy}>
                  <Send aria-hidden="true" />
                  投递 Outbox
                </Button>
                <Button asChild variant="outline">
                  <Link to="/admin/users">
                    <Users aria-hidden="true" />
                    用户管理
                  </Link>
                </Button>
              </>
            )}
            <AccountLink />
            <Button variant="outline" onClick={logout}>
              <LogOut />
              退出登录
            </Button>
          </div>
        </header>
        {releaseCount !== null && (
          <button
            className="text-sm font-medium text-signal hover:underline"
            onClick={() => {
              openReleases((v) => v + 1);
              setSection("requests");
            }}
          >
            待核对新型号 {releaseCount} 条
          </button>
        )}
        <ResultDialog
          error={error}
          message={operationMessage}
          onClose={() => {
            setError("");
            setOperationMessage("");
          }}
        />
        {confirmPrompt && (
          <ConfirmDialog
            title={confirmPrompt.title}
            message={confirmPrompt.message}
            confirmLabel={confirmPrompt.confirmLabel}
            destructive={confirmPrompt.destructive}
            onConfirm={() => {
              confirmPrompt.resolve(true);
              setConfirmPrompt(null);
            }}
            onCancel={() => {
              confirmPrompt.resolve(false);
              setConfirmPrompt(null);
            }}
          />
        )}
        <nav
          aria-label="后台功能"
          className="grid grid-cols-3 gap-1 border-b border-border pb-1.5 sm:flex sm:flex-wrap"
        >
          {sections.map(([id, label]) => (
            <button
              key={id}
              type="button"
              aria-current={section === id ? "page" : undefined}
              className="rounded-md px-1 py-2 text-sm text-muted-foreground sm:px-2.5 hover:bg-muted aria-[current=page]:bg-signal/10 aria-[current=page]:font-semibold aria-[current=page]:text-signal"
              onClick={() => setSection(id)}
            >
              {label}
            </button>
          ))}
        </nav>
        <div hidden={section !== "queue"} className="space-y-4">
          <ReviewQueuePanel context={context} />
          <ReviewRiskPanel context={context} />
        </div>

        {workspace.loadWarnings.length > 0 && (
          <section className="rounded-lg border border-conflict/30 bg-conflict/5 p-4 text-sm">
            <div className="font-medium text-conflict">部分后台模块暂时不可用</div>
            <ul className="mt-2 space-y-1 text-xs text-muted-foreground">
              {workspace.loadWarnings.map((warning) => (
                <li key={warning}>· {warning}</li>
              ))}
            </ul>
            <p className="mt-2 text-xs text-muted-foreground">刷新页面可重试加载失败的模块。</p>
          </section>
        )}

        {workspace.diagnosticsPending ? (
          <p role="status" className="text-sm text-muted-foreground">
            正在加载后台诊断和维护资料…
          </p>
        ) : (
          <>
            <div hidden={section !== "sources"} className="space-y-4">
              <SourcesPanel context={context} />
            </div>
            <div hidden={section !== "requests"}>
              <EntryRequestsPanel
                releaseView={releaseView}
                onCount={setReleaseCount}
                token={token}
                canCreateModels={user.role === "admin"}
              />
            </div>
            {user.role === "admin" && (
              <>
                <div hidden={section !== "editor"}>
                  <EntityEditorPanel token={token} />
                </div>
                <div hidden={section !== "catalog"}>
                  <CatalogPanel context={context} />
                </div>
              </>
            )}
            <div hidden={section !== "specs"}>
              <SpecUpdatesPanel token={token} canAdopt={user.role === "admin"} />
            </div>
            <div hidden={section !== "audit"} className="space-y-4">
              {workspace.claimEntityAudit?.missingOrInvalidCount === 0 &&
                workspace.relationClaimAudit?.repairableCount === 0 &&
                workspace.relationClaimAudit.manualReviewCount === 0 && (
                  <p className="paper-card p-5 text-sm">当前没有待处理的事实关联或关系问题。</p>
                )}
              <ClaimEntityAuditPanel context={context} />
              <RelationAuditPanel context={context} />
            </div>
            <div hidden={section !== "quality"} className="space-y-4">
              <QualityPanel context={context} />
            </div>
            <div hidden={section !== "operations"} className="space-y-4">
              <section className="grid gap-3 sm:grid-cols-5">
                <Metric label="待审核任务" value={pendingQueue.length} />
                <Metric label="已登记信源" value={workspace.sources.length} />
                <Metric label="采集运行" value={workspace.runs.length} />
                <Metric label="邮件 Outbox" value={workspace.outbox.length} />
                <Metric
                  label="正式数据门槛"
                  value={workspace.quality?.liveReady ? "通过" : "未通过"}
                />
              </section>

              {workspace.productionReadiness && (
                <ProductionReadinessPanel readiness={workspace.productionReadiness} />
              )}

              <IntegrationsPanel context={context} />

              {user.role === "admin" && (
                <OperationsPanel
                  operations={workspace.operations}
                  refreshError={operationsError}
                  outbox={workspace.outbox}
                  busy={busy}
                  onRetryOutbox={retryOutbox}
                />
              )}
            </div>
          </>
        )}
      </main>
    </AppShell>
  );
}
