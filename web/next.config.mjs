/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // The API base and token are read server-side only (see app/api/[...path]).
  // Deliberately NOT exposed via NEXT_PUBLIC_* — the browser must never hold
  // a token that can drive the pipeline.
};

export default nextConfig;
