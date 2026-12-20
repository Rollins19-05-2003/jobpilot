"use client";

import { usePathname } from "next/navigation";

import Nav from "./nav";

/** The login page is the one screen that should not show the app chrome —
 *  a nav full of links you cannot open yet is just noise. */
export default function TopBar({ showSignOut }: { showSignOut: boolean }) {
  if (usePathname() === "/login") return null;
  return (
    <header className="topbar">
      <div className="topbar-inner">
        <a className="brand" href="/">
          <span className="dot">◆</span> JobPilot
        </a>
        <Nav showSignOut={showSignOut} />
      </div>
    </header>
  );
}
