import { createFileRoute, Link } from "@tanstack/react-router";
import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  Bell,
  BookOpen,
  Check,
  ExternalLink,
  Globe,
  LogIn,
  LogOut,
  RefreshCw,
  Save,
  Search,
  ShieldCheck,
  UserPlus,
  UserRound,
  Users,
} from "lucide-react";
import { AppShell } from "@/components/layout/AppShell";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { safeReturnTo } from "@/domain/account-return";
import { PasswordField, passwordMinLength } from "@/components/account/PasswordField";
import { ResearchHistory } from "@/components/account/ResearchHistory";
import { useApp } from "@/lib/app-state";
import {
  authSessionExpiredEvent,
  clearAuthToken,
  readAuthToken,
  writeAuthToken,
} from "@/services/auth-session";
import { AuthSessionExpiredError, accountErrorMessage } from "@/services/auth-errors";
import {
  userApi,
  type DecisionInterpretationStatus,
  type FollowItem,
  type ResearchResult,
  type SessionUser,
  type UserNotification,
} from "@/services/user-api";

export const Route = createFileRoute("/account")({
  validateSearch: (search: Record<string, unknown>): { returnTo?: string } => ({
    returnTo: typeof search.returnTo === "string" ? search.returnTo : undefined,
  }),
  head: () => ({ meta: [{ title: "账户 · AI Radar" }] }),
  component: AccountPage,
});

function AccountPage() {
  const { t } = useApp();
  const [token, setToken] = useState("");
  const [user, setUser] = useState<SessionUser | null>(null);
  const [interpretation, setInterpretation] = useState<DecisionInterpretationStatus | null>(null);
  const [following, setFollowing] = useState<FollowItem[]>([]);
  const [notifications, setNotifications] = useState<UserNotification[]>([]);
  const [research, setResearch] = useState<ResearchResult | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [authMode, setAuthMode] = useState<"login" | "register">("login");
  const [authReady, setAuthReady] = useState(false);
  const [rememberMe, setRememberMe] = useState(false);
  useEffect(() => setAuthReady(true), []);

  const loadAccountDetails = useCallback(
    async (activeToken: string) => {
      const [nextFollowing, nextNotifications, nextInterpretation] = await Promise.allSettled([
        userApi.following(activeToken),
        userApi.notifications(activeToken),
        userApi.decisionInterpretation(activeToken),
      ]);
      if (readAuthToken() !== activeToken) return;
      if (nextFollowing.status === "fulfilled") setFollowing(nextFollowing.value);
      if (nextNotifications.status === "fulfilled") setNotifications(nextNotifications.value);
      setInterpretation(
        nextInterpretation.status === "fulfilled" ? nextInterpretation.value : null,
      );
      if (nextFollowing.status === "rejected" || nextNotifications.status === "rejected") {
        setError(
          t(
            "部分账户资料加载失败，请刷新重试。",
            "Some account data could not load. Refresh to retry.",
          ),
        );
      }
    },
    [t],
  );

  const refresh = useCallback(
    async (activeToken: string) => {
      const nextUser = await userApi.me(activeToken);
      if (readAuthToken() !== activeToken) return;
      setUser(nextUser);
      await loadAccountDetails(activeToken);
    },
    [loadAccountDetails],
  );

  useEffect(() => {
    const stored = readAuthToken();
    if (!stored) return;
    setToken(stored);
    refresh(stored).catch((reason: unknown) => {
      if (readAuthToken() && readAuthToken() !== stored) return;
      if (reason instanceof AuthSessionExpiredError) {
        clearAuthToken();
        setToken("");
      }
      setError(accountErrorMessage(reason, t));
    });
  }, [refresh, t]);

  useEffect(() => {
    const expired = () => {
      setToken("");
      setUser(null);
      setInterpretation(null);
      setFollowing([]);
      setNotifications([]);
      setResearch(null);
    };
    window.addEventListener(authSessionExpiredEvent, expired);
    return () => window.removeEventListener(authSessionExpiredEvent, expired);
  }, []);

  const execute = async (operation: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await operation();
    } catch (reason) {
      setError(accountErrorMessage(reason, t));
    } finally {
      setBusy(false);
    }
  };

  const openAccount = (activeToken: string, sessionUser: SessionUser) => {
    setFollowing([]);
    setNotifications([]);
    setInterpretation(null);
    setResearch(null);
    setToken(activeToken);
    setUser(sessionUser);
    const returnTo = safeReturnTo(
      new URLSearchParams(window.location.search).get("returnTo"),
      window.location.origin,
      sessionUser.role,
    );
    if (returnTo) {
      window.location.assign(returnTo);
      return;
    }
    void loadAccountDetails(activeToken);
  };

  const login = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void execute(async () => {
      const response = await userApi.login(
        String(form.get("email")),
        String(form.get("password")),
        rememberMe,
      );
      writeAuthToken(response.accessToken, rememberMe, response.expiresIn);
      openAccount(response.accessToken, response.user);
    });
  };

  const register = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const password = String(form.get("password"));
    if (password.length < passwordMinLength) {
      setError(
        t(
          `密码至少需要 ${passwordMinLength} 个字符。`,
          `Your password must contain at least ${passwordMinLength} characters.`,
        ),
      );
      return;
    }
    if (password !== String(form.get("confirmPassword"))) {
      setError(t("两次输入的密码不一致。", "The passwords do not match."));
      event.currentTarget.querySelector<HTMLInputElement>('input[name="confirmPassword"]')?.focus();
      return;
    }
    void execute(async () => {
      const response = await userApi.register(String(form.get("email")), password);
      writeAuthToken(response.accessToken);
      openAccount(response.accessToken, response.user);
    });
  };

  if (!userApi.configured) {
    return (
      <AppShell>
        <Notice
          text={t(
            "当前页面未配置账户服务。请从发布版本打开账户页。",
            "Account services are unavailable on this build. Open the account page on the published site.",
          )}
        />
      </AppShell>
    );
  }

  if (!user) {
    const isRegistering = authMode === "register";
    return (
      <AppShell>
        <div className="account-auth">
          <form
            method="post"
            className="account-auth__card"
            onSubmit={isRegistering ? register : login}
          >
            <div className="account-auth__icon" aria-hidden="true">
              {isRegistering ? <UserPlus /> : <UserRound />}
            </div>
            <header className="account-auth__header">
              <h1>
                {isRegistering
                  ? t("创建账户", "Create an account")
                  : t("登录 AI Radar", "Sign in to AI Radar")}
              </h1>
              <p>
                {isRegistering
                  ? t(
                      "创建普通用户账户，用于跨设备保存关注、通知和私密研究。",
                      "Create a personal account to sync follows, notifications, and private research.",
                    )
                  : t(
                      "登录后，关注、通知和研究记录将在不同设备间同步。",
                      "Sign in to sync follows, notifications, and research across devices.",
                    )}
              </p>
            </header>

            {token && error && (
              <Button
                type="button"
                variant="outline"
                disabled={busy}
                onClick={() => void execute(() => refresh(token))}
              >
                <RefreshCw aria-hidden="true" />
                {t("重新加载账户", "Reload account")}
              </Button>
            )}

            <div className="account-auth__fields">
              <label>
                <span>{t("邮箱", "Email")}</span>
                <Input
                  name="email"
                  type="email"
                  id="account-email"
                  autoComplete="username"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  inputMode="email"
                  disabled={busy}
                  placeholder="you@example.com"
                  required
                />
              </label>
              <PasswordField
                key={authMode}
                id="account-password"
                name="password"
                label={t("密码", "Password")}
                creating={isRegistering}
                disabled={busy}
              />
              {isRegistering && (
                <PasswordField
                  id="account-confirm-password"
                  name="confirmPassword"
                  showHint={false}
                  label={t("确认密码", "Confirm password")}
                  creating
                  disabled={busy}
                />
              )}
            </div>

            {!isRegistering && (
              <div className="account-auth__options">
                <label className="account-auth__remember">
                  <input
                    type="checkbox"
                    name="rememberMe"
                    checked={rememberMe}
                    disabled={busy}
                    onChange={(event) => setRememberMe(event.target.checked)}
                    aria-describedby="account-remember-hint"
                  />
                  <span>{t("保持登录，最长 7 天", "Keep me signed in for up to 7 days")}</span>
                </label>
                <p id="account-remember-hint">
                  {t(
                    "仅在个人设备上勾选。记住密码可使用浏览器的保存密码功能。",
                    "Use on your own device. Your browser can save and autofill your password.",
                  )}
                </p>
              </div>
            )}

            {error && (
              <p className="account-auth__error" role="alert">
                {error}
              </p>
            )}
            <Button className="account-auth__submit" disabled={busy || !authReady}>
              {isRegistering ? <UserPlus aria-hidden="true" /> : <LogIn aria-hidden="true" />}
              {busy
                ? isRegistering
                  ? t("正在创建…", "Creating account…")
                  : t("正在登录…", "Signing in…")
                : isRegistering
                  ? t("创建账户", "Create account")
                  : t("登录", "Sign in")}
            </Button>

            <p className="account-auth__switch">
              {isRegistering
                ? t("已有账户？", "Already have an account?")
                : t("还没有账户？", "New to AI Radar?")}
              <button
                className="inline-flex items-center gap-1"
                type="button"
                disabled={busy}
                onClick={() => {
                  setAuthMode(isRegistering ? "login" : "register");
                  setError("");
                }}
              >
                {isRegistering ? (
                  <LogIn aria-hidden="true" className="size-3.5" />
                ) : (
                  <UserPlus aria-hidden="true" className="size-3.5" />
                )}
                {isRegistering ? t("返回登录", "Sign in") : t("注册", "Create one")}
              </button>
            </p>
          </form>
        </div>
      </AppShell>
    );
  }

  return (
    <AppShell>
      <main className="mx-auto max-w-5xl space-y-7 px-4 py-8 md:px-6">
        <header className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <div className="text-xs uppercase tracking-widest text-signal">
              {t("已登录", "Signed in")}
            </div>
            <h1 className="mt-1 font-serif text-3xl font-semibold">我的账户</h1>
            <p className="mt-2 text-sm text-muted-foreground">
              {user.email} ·{" "}
              {user.role === "admin"
                ? t("管理员", "Administrator")
                : user.role === "reviewer"
                  ? t("审核员", "Reviewer")
                  : t("个人账户", "Personal account")}
            </p>
          </div>
          <div className="account-actions">
            {user.role === "admin" && (
              <Button asChild variant="outline">
                <Link to="/admin/users">
                  <Users aria-hidden="true" />
                  {t("用户管理", "User management")}
                </Link>
              </Button>
            )}
            {(user.role === "reviewer" || user.role === "admin") && (
              <Button asChild variant="outline">
                <Link to="/admin/review">
                  <ShieldCheck />
                  审核工作台
                </Link>
              </Button>
            )}
            <Button
              variant="outline"
              disabled={busy}
              onClick={() =>
                void execute(async () => {
                  try {
                    await userApi.logout(token);
                  } finally {
                    clearAuthToken();
                    setUser(null);
                    setInterpretation(null);
                    setToken("");
                    setFollowing([]);
                    setNotifications([]);
                    setResearch(null);
                  }
                })
              }
            >
              <LogOut />
              {t("退出登录", "Sign out")}
            </Button>
          </div>
        </header>
        {error && <Notice text={error} destructive />}

        <section
          aria-labelledby="interpretation-heading"
          className="space-y-2 border-y border-border py-4"
        >
          <h2 id="interpretation-heading" className="text-sm font-medium">
            {t("任务理解服务", "Task interpretation service")}
          </h2>
          <p className="text-sm text-muted-foreground" role="status">
            {interpretation === null
              ? t("刷新页面后重试。", "Reload the page to retry.")
              : !interpretation.enabled
                ? t("任务描述由本站解析。", "This site processes your task description.")
                : t(
                    `提交研究可能调用外部服务并产生费用。剩余 ${interpretation.remainingCalls} 次。${interpretation.blocked || interpretation.inFlightOrInterrupted ? "当前调用已暂停。" : ""}`,
                    `Research submissions may use an external service and incur costs. ${interpretation.remainingCalls} calls left.${interpretation.blocked || interpretation.inFlightOrInterrupted ? " Calls are currently paused." : ""}`,
                  )}
          </p>
        </section>

        {/* Keyed by token: signing in as someone else never shows the old list. */}
        <ResearchHistory key={token} token={token} />

        <section className="grid gap-5 lg:grid-cols-2">
          <form
            className="paper-card space-y-4 p-5"
            onSubmit={(event) => {
              event.preventDefault();
              const form = new FormData(event.currentTarget);
              void execute(async () => {
                await userApi.follow(
                  token,
                  String(form.get("entityId")),
                  String(form.get("intensity")) as FollowItem["intensity"],
                );
                await refresh(token);
              });
            }}
          >
            <h2 className="flex items-center gap-2 font-serif text-xl font-semibold">
              <Bell className="h-5 w-5 text-signal" />
              真实关注
            </h2>
            <Input name="entityId" placeholder="实体 ID，例如 e-gpt" required />
            <select
              name="intensity"
              className="h-9 w-full rounded-md border border-input bg-background px-3 text-sm"
              defaultValue="digest"
            >
              <option value="silent">静默</option>
              <option value="digest">摘要</option>
              <option value="instant">重要变化即时通知</option>
            </select>
            <Button disabled={busy}>
              <Save aria-hidden="true" />
              保存关注
            </Button>
            <div className="space-y-2 text-sm">
              {following.map((item) => (
                <div key={item.id} className="rounded-md border border-border p-3">
                  {item.entityId} · {item.intensity}
                </div>
              ))}
            </div>
          </form>

          <form
            className="paper-card space-y-4 p-5"
            onSubmit={(event) => {
              event.preventDefault();
              const form = new FormData(event.currentTarget);
              void execute(async () => {
                setUser(
                  await userApi.preferences(
                    token,
                    form.get("enabled") === "on",
                    String(form.get("hour")),
                  ),
                );
              });
            }}
          >
            <h2 className="font-serif text-xl font-semibold">每日邮件摘要</h2>
            <label className="flex items-center gap-2 text-sm">
              <input name="enabled" type="checkbox" defaultChecked={user.dailyDigestEnabled} />
              启用摘要
            </label>
            <Input name="hour" type="time" defaultValue={user.digestHour} required />
            <Button disabled={busy}>
              <Save aria-hidden="true" />
              保存偏好
            </Button>
          </form>
        </section>

        <form
          className="paper-card space-y-4 p-5"
          onSubmit={(event) => {
            event.preventDefault();
            const form = new FormData(event.currentTarget);
            void execute(async () => {
              setResearch(
                await userApi.research(token, {
                  question: String(form.get("question")),
                  language: "zh",
                }),
              );
            });
          }}
        >
          <h2 className="flex items-center gap-2 font-serif text-xl font-semibold">
            <BookOpen className="h-5 w-5 text-signal" />
            基于已收录资料的私密研究
          </h2>
          <Input name="question" placeholder="例如：GPT 最近有什么已核验变化？" required />
          <Button disabled={busy}>
            <Search aria-hidden="true" />
            开始研究
          </Button>
          {research && (
            <div className="rounded-md border border-border p-4">
              <div className="text-xs uppercase text-muted-foreground">{research.status}</div>
              <div className="mt-3 whitespace-pre-wrap text-sm">{research.summary}</div>
              <div className="mt-3 text-sm text-muted-foreground">
                {t(
                  `引用 ${research.claimIds.length} 条事实`,
                  `${research.claimIds.length} cited facts`,
                )}
              </div>
              {!research.publishedSlug && (
                <Button
                  className="mt-4"
                  variant="outline"
                  type="button"
                  onClick={() =>
                    void execute(async () => {
                      setResearch(await userApi.publishResearch(token, research.id));
                    })
                  }
                >
                  <Globe aria-hidden="true" />
                  主动公开
                </Button>
              )}
              {research.publishedSlug && (
                <Button className="mt-4" variant="outline" asChild>
                  <Link to="/share/$id" params={{ id: research.publishedSlug }}>
                    <ExternalLink aria-hidden="true" />
                    查看公开页面
                  </Link>
                </Button>
              )}
            </div>
          )}
        </form>

        <section className="paper-card p-5">
          <h2 className="font-serif text-xl font-semibold">站内通知</h2>
          <div className="mt-4 divide-y divide-border">
            {notifications.map((notification) => (
              <div key={notification.id} className="flex items-start justify-between gap-3 py-3">
                <div>
                  <div className="text-sm font-medium">{notification.title}</div>
                  <div className="mt-1 text-xs text-muted-foreground">
                    {notification.entityId} · {notification.priority}
                  </div>
                </div>
                {!notification.readAt && (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() =>
                      void execute(async () => {
                        await userApi.markRead(token, notification.id);
                        await refresh(token);
                      })
                    }
                  >
                    <Check />
                    已读
                  </Button>
                )}
              </div>
            ))}
          </div>
        </section>
      </main>
    </AppShell>
  );
}

function Notice({ text, destructive = false }: { text: string; destructive?: boolean }) {
  return (
    <div
      className={`mx-auto my-8 max-w-3xl rounded-lg border p-5 text-sm ${
        destructive ? "border-destructive/40 bg-destructive/5" : "border-border bg-card"
      }`}
    >
      {text}
    </div>
  );
}
