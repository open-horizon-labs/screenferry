//! Connect only to the stock NanoKVM service on loopback. Its factory certificate
//! is self-signed and has no SAN; trust the installed leaf, not arbitrary localhost certs.
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::{ring, verify_tls12_signature, verify_tls13_signature};
use rustls::pki_types::{CertificateDer, ServerName, UnixTime, pem::PemObject};
use rustls::{ClientConfig, ClientConnection, DigitallySignedStruct, SignatureScheme, StreamOwned};
use std::fs;
use std::io;
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::sync::Arc;
use std::time::Duration;
use tungstenite::client::{IntoClientRequest, client_with_config};
use tungstenite::http::{HeaderValue, header};
use tungstenite::protocol::{WebSocket, WebSocketConfig};

pub type Socket = WebSocket<StreamOwned<ClientConnection, TcpStream>>;
pub const VIDEO: &str = "/api/stream/h264/direct";
pub const CONTROL: &str = "/api/ws";
const TIMEOUT: Duration = Duration::from_secs(5);
const LOGIN: &str = "NanoKVM session missing or expired; run host/kvm-login again";

#[derive(Debug)]
struct InstalledCert {
    leaf: CertificateDer<'static>,
    algorithms: rustls::crypto::WebPkiSupportedAlgorithms,
}

impl ServerCertVerifier for InstalledCert {
    fn verify_server_cert(
        &self,
        leaf: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        if leaf != &self.leaf {
            return Err(rustls::Error::InvalidCertificate(
                rustls::CertificateError::UnknownIssuer,
            ));
        }
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        msg: &[u8],
        cert: &CertificateDer<'_>,
        sig: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls12_signature(msg, cert, sig, &self.algorithms)
    }

    fn verify_tls13_signature(
        &self,
        msg: &[u8],
        cert: &CertificateDer<'_>,
        sig: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls13_signature(msg, cert, sig, &self.algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.algorithms.supported_schemes()
    }
}

pub struct Vendor {
    tls: Arc<ClientConfig>,
    cookie: HeaderValue,
}

impl Vendor {
    pub fn local() -> io::Result<Self> {
        let cert =
            CertificateDer::from_pem_file("/etc/kvm/server.crt").map_err(io::Error::other)?;
        // Only the pinned, same-device Go service uses this TLS connection.
        // ring cross-builds for ARMv7 musl without a device sysroot.
        #[expect(
            deprecated,
            reason = "post-quantum key exchange not required for loopback"
        )]
        let provider = ring::default_provider();
        let verifier = InstalledCert {
            leaf: cert,
            algorithms: provider.signature_verification_algorithms,
        };
        let tls = ClientConfig::builder_with_provider(Arc::new(provider))
            .with_safe_default_protocol_versions()
            .map_err(io::Error::other)?
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(verifier))
            .with_no_client_auth();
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
            tls: Arc::new(tls),
            cookie,
        })
    }

    pub fn open(&self, path: &str) -> io::Result<Socket> {
        let tcp =
            TcpStream::connect_timeout(&SocketAddr::from((Ipv4Addr::LOCALHOST, 443)), TIMEOUT)?;
        tcp.set_nodelay(true)?;
        tcp.set_read_timeout(Some(TIMEOUT))?;
        tcp.set_write_timeout(Some(TIMEOUT))?;
        let conn =
            ClientConnection::new(self.tls.clone(), ServerName::try_from("localhost").unwrap())
                .map_err(io::Error::other)?;
        let mut req = format!("wss://localhost{path}")
            .into_client_request()
            .map_err(io::Error::other)?;
        req.headers_mut()
            .insert(header::COOKIE, self.cookie.clone());
        req.headers_mut().insert(
            header::ORIGIN,
            HeaderValue::from_static("https://localhost"),
        );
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
        match client_with_config(req, StreamOwned::new(conn, tcp), Some(config)) {
            Ok((socket, _)) => Ok(socket),
            Err(tungstenite::HandshakeError::Failure(tungstenite::Error::Http(response))) => Err(
                io::Error::other(format!("{path}: HTTP {}. {LOGIN}", response.status())),
            ),
            Err(err) => Err(io::Error::other(format!("{path}: {err}"))),
        }
    }
}
