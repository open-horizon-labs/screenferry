//! Only the stock service on loopback. Transport is fixed at build time:
//! a failed Go certificate check can never fall back to plain HTTP.
#[cfg(not(target_arch = "riscv64"))]
mod go;
use std::fs;
use std::io;
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::time::Duration;
use tungstenite::client::{IntoClientRequest, client_with_config};
use tungstenite::http::{HeaderValue, header};
use tungstenite::protocol::{WebSocket, WebSocketConfig};

#[cfg(not(target_arch = "riscv64"))]
pub type Socket = WebSocket<go::Stream>;
#[cfg(target_arch = "riscv64")]
pub type Socket = WebSocket<TcpStream>;

pub fn tcp(socket: &Socket) -> &TcpStream {
    #[cfg(not(target_arch = "riscv64"))]
    return socket.get_ref().get_ref();
    #[cfg(target_arch = "riscv64")]
    return socket.get_ref();
}

pub const ORIGINAL: bool = cfg!(target_arch = "riscv64");
pub const VIDEO: &str = if ORIGINAL {
    "/api/stream/h264/direct?flow=4"
} else {
    "/api/stream/h264/direct"
};
pub const CONTROL: &str = "/api/ws";
const TIMEOUT: Duration = Duration::from_secs(5);
const LOGIN: &str = "NanoKVM session missing or expired; run host/kvm-login again";

pub struct Vendor {
    #[cfg(not(target_arch = "riscv64"))]
    tls: go::Tls,
    cookie: HeaderValue,
}

impl Vendor {
    pub fn local() -> io::Result<Self> {
        let session = fs::read_to_string("/var/lib/kvmferry/session").map_err(|e| {
            if e.kind() == io::ErrorKind::NotFound {
                io::Error::other(LOGIN)
            } else {
                e
            }
        })?;
        let token = session.trim();
        if token.is_empty()
            || !token
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        {
            return Err(io::Error::other(LOGIN));
        }
        let mut cookie = HeaderValue::from_str(&format!("nano-kvm-token={token}"))
            .map_err(|_| io::Error::other(LOGIN))?;
        cookie.set_sensitive(true);
        Ok(Self {
            #[cfg(not(target_arch = "riscv64"))]
            tls: go::tls()?,
            cookie,
        })
    }

    pub fn open(&self, path: &str) -> io::Result<Socket> {
        let (port, scheme, origin) = if ORIGINAL {
            (80, "ws", "http://localhost")
        } else {
            (443, "wss", "https://localhost")
        };
        let tcp =
            TcpStream::connect_timeout(&SocketAddr::from((Ipv4Addr::LOCALHOST, port)), TIMEOUT)?;
        tcp.set_nodelay(true)?;
        tcp.set_read_timeout(Some(TIMEOUT))?;
        tcp.set_write_timeout(Some(TIMEOUT))?;
        #[cfg(not(target_arch = "riscv64"))]
        let tcp = go::connect(&self.tls, tcp)?;
        let mut req = format!("{scheme}://localhost{path}")
            .into_client_request()
            .map_err(io::Error::other)?;
        req.headers_mut()
            .insert(header::COOKIE, self.cookie.clone());
        req.headers_mut()
            .insert(header::ORIGIN, HeaderValue::from_static(origin));
        let limit = if path == VIDEO {
            8 * 1024 * 1024 + 9
        } else {
            64 * 1024
        };
        let config = WebSocketConfig::default()
            .read_buffer_size(16384)
            .write_buffer_size(4096)
            .max_frame_size(Some(limit))
            .max_message_size(Some(limit));
        match client_with_config(req, tcp, Some(config)) {
            Ok((socket, _)) => Ok(socket),
            Err(tungstenite::HandshakeError::Failure(tungstenite::Error::Http(response))) => Err(
                io::Error::other(format!("{path}: HTTP {}. {LOGIN}", response.status())),
            ),
            Err(err) => Err(io::Error::other(format!("{path}: {err}"))),
        }
    }
}
