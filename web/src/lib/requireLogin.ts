import { useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "@/contexts/AuthContext";

/** Google sign-in leaves the site and comes back to the home page, so the page to return to
 *  is kept here (this tab only) and App sends the user back once they're signed in. */
const RETURN_KEY = "returnTo";
export const saveReturnTo = (path: string) => sessionStorage.setItem(RETURN_KEY, path);
export function takeReturnTo(): string | null {
  const path = sessionStorage.getItem(RETURN_KEY);
  sessionStorage.removeItem(RETURN_KEY);
  return path;
}

/** For actions that need an account: true if signed in; otherwise sends them to sign in
 *  (coming back to this page afterwards) and returns false. */
export function useRequireLogin() {
  const { session } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  return () => {
    if (session) return true;
    navigate("/login", { state: { from: location.pathname + location.search } });
    return false;
  };
}
