import { FormEvent, useState } from "react";
import { login, register } from "../api";

export function Login({ onLoggedIn }: { onLoggedIn: (token: string, user: string) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent, mode: "login" | "register") {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      if (mode === "register") await register(username, password);
      const token = await login(username, password);
      onLoggedIn(token, username);
    } catch (err) {
      setError(err instanceof Error ? err.message : "操作失败");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login-page">
      <form className="login-card" onSubmit={(e) => submit(e, "login")}>
        <h1>企业助手</h1>
        <p className="muted">渠道账号与内部账号无关；登录后按机器人提示完成绑定。</p>
        <label>
          账号
          <input value={username} onChange={(e) => setUsername(e.target.value)}
                 autoComplete="username" required />
        </label>
        <label>
          密码
          <input type="password" value={password} onChange={(e) => setPassword(e.target.value)}
                 autoComplete="current-password" required />
        </label>
        {error && <div className="error">{error}</div>}
        <div className="login-actions">
          <button type="submit" disabled={busy}>登录</button>
          <button type="button" className="secondary" disabled={busy}
                  onClick={(e) => submit(e as unknown as FormEvent, "register")}>
            注册新账号
          </button>
        </div>
      </form>
    </div>
  );
}