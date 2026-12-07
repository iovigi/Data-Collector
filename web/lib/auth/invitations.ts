export const invitationRoute = "/invitations/accept";

export function invitationCode(id: string, token: string): string {
  return `${id}.${token}`;
}

export function invitationLink(id: string, token: string): string {
  const fragment = new URLSearchParams({ code: invitationCode(id, token) });
  return new URL(`${invitationRoute}#${fragment}`, window.location.origin).href;
}
