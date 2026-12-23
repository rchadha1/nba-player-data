import { useEffect } from "react";
import { BrowserRouter, Routes, Route, NavLink, Navigate, useLocation, useNavigate } from "react-router-dom";
import { AuthProvider, useAuth } from "@/contexts/AuthContext";
import { useModelChoice } from "@/lib/modelChoice";
import { takeReturnTo } from "@/lib/requireLogin";
import PlayerSearch from "./pages/PlayerSearch";
import PlayerDetail from "./pages/PlayerDetail";
import GameRosterPage from "./pages/GameRoster";
import Bets from "./pages/Bets";
import Login from "./pages/Login";

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { session, loading } = useAuth();
  const location = useLocation();
  if (loading) return null;
  if (!session) return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />;
  return <>{children}</>;
}

function NavBar() {
  const { session, user, signOut } = useAuth();
  const model = useModelChoice();
  return (
    <nav className="flex flex-wrap gap-x-4 gap-y-2 mb-6 border-b pb-3 items-center">
      <NavLink to="/" end className={({ isActive }) => isActive ? "text-sm md:text-base font-semibold" : "text-sm md:text-base text-muted-foreground hover:text-foreground"}>
        Players
      </NavLink>
      <NavLink to="/picks" className={({ isActive }) => isActive ? "text-sm md:text-base font-semibold" : "text-sm md:text-base text-muted-foreground hover:text-foreground"}>
        Picks
      </NavLink>
      <div style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: 12 }}>
        <div className="flex rounded border border-border overflow-hidden text-xs" title="Blend = 90% model, 10% Kalshi's price">
          {(["original", "blend"] as const).map((c) => (
            <button key={c} onClick={() => model.set(c)}
              className={model.choice === c ? "whitespace-nowrap px-2 py-1 bg-primary text-primary-foreground font-semibold" : "whitespace-nowrap px-2 py-1 text-muted-foreground hover:text-foreground"}>
              {c === "original" ? "Original" : "Blend"}
            </button>
          ))}
        </div>
        {session ? (
          <>
            <span className="hidden sm:inline text-xs md:text-sm text-muted-foreground">{user?.email}</span>
            <button onClick={signOut} className="whitespace-nowrap text-xs md:text-sm text-muted-foreground hover:text-foreground underline">
              Sign out
            </button>
          </>
        ) : (
          <NavLink to="/login" className="whitespace-nowrap text-xs md:text-sm text-muted-foreground hover:text-foreground underline">
            Sign in
          </NavLink>
        )}
      </div>
    </nav>
  );
}

function AppRoutes() {
  const { session, loading } = useAuth();
  const navigate = useNavigate();

  // Back from Google sign-in (which lands on the home page): return to where they started
  useEffect(() => {
    if (!session) return;
    const path = takeReturnTo();
    if (path) navigate(path, { replace: true });
  }, [session, navigate]);

  if (loading) return null;

  return (
    <div className="w-full max-w-4xl lg:max-w-5xl xl:max-w-6xl mx-auto p-4 md:p-6 lg:p-8">
      <NavBar />
      <Routes>
        <Route path="/login" element={session ? <Navigate to="/" replace /> : <Login />} />
        <Route path="/" element={<PlayerSearch />} />
        <Route path="/players/:playerId" element={<PlayerDetail />} />
        <Route path="/games/:gameId" element={<GameRosterPage />} />
        <Route path="/picks" element={<ProtectedRoute><Bets /></ProtectedRoute>} />
        <Route path="/bets" element={<Navigate to="/picks" replace />} />
      </Routes>
    </div>
  );
}

function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <AppRoutes />
      </AuthProvider>
    </BrowserRouter>
  );
}

export default App;
