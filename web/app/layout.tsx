import type { Metadata } from "next";
import "./globals.css";
import TopBar from "./topbar";
import { authRequired, isConfigured } from "../lib/auth";

export const metadata: Metadata = {
  title: "JobPilot",
  description: "Automated job sourcing, scoring and outreach.",
  // A private dashboard has no business in a search index.
  robots: { index: false, follow: false },
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  // Offering "Sign out" when nothing is signed in (local dev) would be a lie.
  const showSignOut = authRequired() && isConfigured();
  return (
    <html lang="en">
      <body>
        <TopBar showSignOut={showSignOut} />
        <main className="shell">{children}</main>
      </body>
    </html>
  );
}
