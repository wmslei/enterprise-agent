import { useCallback, useState } from "react";
import { clearSession, saveSession, savedToken, savedUser } from "./api";
import { ChatView } from "./components/ChatView";
import { Login } from "./components/Login";

export function App() {
  const [token, setToken] = useState<string | null>(() => savedToken());
  const [user, setUser] = useState<string | null>(() => savedUser());

  const onLoggedIn = useCallback((t: string, u: string) => {
    saveSession(t, u);
    setToken(t);
    setUser(u);
  }, []);

  const onLoggedOut = useCallback(() => {
    clearSession();
    setToken(null);
    setUser(null);
  }, []);

  if (!token) return <Login onLoggedIn={onLoggedIn} />;
  return <ChatView token={token} user={user ?? ""} onLoggedOut={onLoggedOut} />;
}