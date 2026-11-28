const backend = `http://127.0.0.1:${process.env.WANDA_PORT ?? "5000"}`

/** @type {import('next').NextConfig} */
const nextConfig = {
  devIndicators: false,
  async rewrites() {
    return [
      {
        source: "/api/:path*",
        destination: `${backend}/api/:path*`,
      },
      {
        source: "/video_feed",
        destination: `${backend}/video_feed`,
      },
      {
        source: "/socket.io/:path*",
        destination: `${backend}/socket.io/:path*`,
      },
      {
        source: "/captures/:path*",
        destination: `${backend}/api/captures/:path*`,
      },
    ]
  },
}

export default nextConfig
