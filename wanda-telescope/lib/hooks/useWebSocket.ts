"use client"

import { useEffect, useState } from "react"
import { io, type Socket } from "socket.io-client"

const API_BASE = (process.env.NEXT_PUBLIC_API_URL || "/api").replace(/\/$/, "")
const WS_BASE = process.env.NEXT_PUBLIC_WS_URL?.replace(/\/$/, "")
  || (API_BASE.startsWith("http") ? new URL(API_BASE).origin : "")

const initialState = {
  socket: null as Socket | null,
  isConnected: false,
  isReconnecting: false,
  connectionAttempts: 0,
}

export function useWebSocket(namespace: string) {
  const [state, setState] = useState(initialState)

  useEffect(() => {
    if (!namespace) return

    // Each subscriber owns its socket so the cleanup of one component cannot disconnect another.
    const socket = io(`${WS_BASE}${namespace}`, {
      transports: ["websocket"],
      forceNew: true,
      timeout: 5000,
    })

    const connected = () => setState({
      socket,
      isConnected: true,
      isReconnecting: false,
      connectionAttempts: 0,
    })
    const disconnected = () => setState({
      socket,
      isConnected: false,
      isReconnecting: socket.active,
      connectionAttempts: 0,
    })
    const reconnecting = (attempt: number) => setState({
      socket,
      isConnected: false,
      isReconnecting: true,
      connectionAttempts: attempt,
    })

    socket.on("connect", connected)
    socket.on("disconnect", disconnected)
    socket.on("connect_error", disconnected)
    socket.io.on("reconnect_attempt", reconnecting)

    return () => {
      socket.io.off("reconnect_attempt", reconnecting)
      socket.removeAllListeners()
      socket.disconnect()
    }
  }, [namespace])

  return state
}
