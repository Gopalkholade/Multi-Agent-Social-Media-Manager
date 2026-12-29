import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Social Agent Studio — Multi-Tenant AI Editorial Platform",
  description:
    "Proof-grounded multi-agent social media manager with tiered FinOps, Indian regulatory gates, and HITL approvals.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className="dark">
      <body className="min-h-screen antialiased selection:bg-sky-500/30 selection:text-sky-200">
        {children}
      </body>
    </html>
  );
}
