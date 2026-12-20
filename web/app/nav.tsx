"use client";

import { usePathname } from "next/navigation";
import Link from "next/link";

const LINKS = [
  { href: "/", label: "Today" },
  { href: "/jobs", label: "Jobs" },
  { href: "/outreach", label: "Outreach" },
  { href: "/send-list", label: "Send list" },
  { href: "/companies", label: "Companies" },
  { href: "/settings", label: "Settings" },
];

export default function Nav({ showSignOut = false }: { showSignOut?: boolean }) {
  const path = usePathname();
  return (
    <nav className="main">
      {LINKS.map((l) => (
        <Link
          key={l.href}
          href={l.href}
          className={l.href === "/" ? (path === "/" ? "active" : "") : path.startsWith(l.href) ? "active" : ""}
        >
          {l.label}
        </Link>
      ))}
      {showSignOut && <a className="signout" href="/auth/logout">Sign out</a>}
    </nav>
  );
}
