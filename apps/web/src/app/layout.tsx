import type { Metadata } from "next";
import { Geist } from "next/font/google";
import "./globals.css";
import { RefreshOnReturn } from "@/components/refresh-on-return";

const geistSans = Geist({
  variable: "--font-geist-sans",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  title: "Fynd — competition index",
  description: "Discover competitions and review their canonical details and public sources.",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html
      lang="en"
      className={`${geistSans.variable} h-full antialiased`}
    >
      <body className="min-h-full flex flex-col"><RefreshOnReturn />{children}</body>
    </html>
  );
}
