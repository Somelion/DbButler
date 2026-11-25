import { createContext, useContext } from "react";

// Who is logged in (Sprint 16), provided by AuthGate:
//   { user: { username, role, kind }, logout(), changePassword() }
// Roles: viewer < dba < admin. The backend enforces them on every request;
// the UI only hides what the role can't do.
export const CurrentUserContext = createContext(null);

const RANK = { viewer: 1, dba: 2, admin: 3 };

export const useCurrentUser = () => useContext(CurrentUserContext);

export function roleAtLeast(role, needed) {
  return (RANK[role] ?? 0) >= RANK[needed];
}

// useCan("dba"): write actions and AI runs. useCan("admin"): users,
// connections, settings and the AI provider.
export function useCan(needed) {
  const context = useContext(CurrentUserContext);
  return roleAtLeast(context?.user?.role, needed);
}
