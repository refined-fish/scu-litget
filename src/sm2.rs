use base64::{engine::general_purpose::STANDARD as B64, Engine};
use num_bigint::BigUint;
use num_traits::{One, Zero};
use rand::RngCore;
use sm3::{Digest, Sm3};
use std::sync::OnceLock;

use crate::models::AppError;

struct CurveParams {
    p: BigUint,
    a: BigUint,
    b: BigUint,
    n: BigUint,
    gx: BigUint,
    gy: BigUint,
}

fn curve() -> &'static CurveParams {
    static PARAMS: OnceLock<CurveParams> = OnceLock::new();
    PARAMS.get_or_init(|| CurveParams {
        p: BigUint::parse_bytes(
            b"FFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFF",
            16,
        )
        .unwrap(),
        a: BigUint::parse_bytes(
            b"FFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF00000000FFFFFFFFFFFFFFFC",
            16,
        )
        .unwrap(),
        b: BigUint::parse_bytes(
            b"28E9FA9E9D9F5E344D5A9E4BCF6509A7F39789F515AB8F92DDBCBD414D940E93",
            16,
        )
        .unwrap(),
        n: BigUint::parse_bytes(
            b"FFFFFFFEFFFFFFFFFFFFFFFFFFFFFFFF7203DF6B21C6052B53BBF40939D54123",
            16,
        )
        .unwrap(),
        gx: BigUint::parse_bytes(
            b"32C4AE2C1F1981195F9904466A39C9948FE30BBFF2660BE1715A4589334C74C7",
            16,
        )
        .unwrap(),
        gy: BigUint::parse_bytes(
            b"BC3736A2F4F6779C59BDCEE36B692153D0A9877CC62A474002DF32E52139F0A0",
            16,
        )
        .unwrap(),
    })
}

#[derive(Clone, Debug)]
struct Point {
    x: BigUint,
    y: BigUint,
}

fn mod_sub(a: &BigUint, b: &BigUint, m: &BigUint) -> BigUint {
    let am = a % m;
    let bm = b % m;
    if am >= bm {
        am - bm
    } else {
        m - (bm - am)
    }
}

fn mod_inv(a: &BigUint, p: &BigUint) -> BigUint {
    // Fermat's little theorem on prime field p: a^(p-2) mod p
    let exp = p - BigUint::from(2u32);
    a.modpow(&exp, p)
}

fn on_curve(pt: &Point, c: &CurveParams) -> bool {
    if pt.x >= c.p || pt.y >= c.p {
        return false;
    }
    let lhs = (&pt.y * &pt.y) % &c.p;
    let x3 = pt.x.modpow(&BigUint::from(3u32), &c.p);
    let ax = (&c.a * &pt.x) % &c.p;
    let rhs = (x3 + ax + &c.b) % &c.p;
    lhs == rhs
}

fn point_add(p1: Option<&Point>, p2: Option<&Point>, c: &CurveParams) -> Option<Point> {
    let Some(p1) = p1 else {
        return p2.cloned();
    };
    let Some(p2) = p2 else {
        return Some(p1.clone());
    };
    if p1.x == p2.x {
        if (&p1.y + &p2.y) % &c.p == BigUint::zero() {
            return None;
        }
        let num = (BigUint::from(3u32) * &p1.x * &p1.x + &c.a) % &c.p;
        let den = (BigUint::from(2u32) * &p1.y) % &c.p;
        let lam = (num * mod_inv(&den, &c.p)) % &c.p;
        let x3 = mod_sub(&mod_sub(&((&lam * &lam) % &c.p), &p1.x, &c.p), &p2.x, &c.p);
        let y3 = mod_sub(&((&lam * mod_sub(&p1.x, &x3, &c.p)) % &c.p), &p1.y, &c.p);
        Some(Point { x: x3, y: y3 })
    } else {
        let num = mod_sub(&p2.y, &p1.y, &c.p);
        let den = mod_sub(&p2.x, &p1.x, &c.p);
        let lam = (num * mod_inv(&den, &c.p)) % &c.p;
        let x3 = mod_sub(&mod_sub(&((&lam * &lam) % &c.p), &p1.x, &c.p), &p2.x, &c.p);
        let y3 = mod_sub(&((&lam * mod_sub(&p1.x, &x3, &c.p)) % &c.p), &p1.y, &c.p);
        Some(Point { x: x3, y: y3 })
    }
}

fn scalar_mul(k: &BigUint, pt: &Point, c: &CurveParams) -> Option<Point> {
    let mut res: Option<Point> = None;
    let mut addend = pt.clone();
    let mut rem = k.clone();
    while !rem.is_zero() {
        if (&rem & BigUint::one()) == BigUint::one() {
            res = point_add(res.as_ref(), Some(&addend), c);
        }
        addend = point_add(Some(&addend), Some(&addend), c)?;
        rem >>= 1;
    }
    res
}

fn to_32_be(n: &BigUint) -> [u8; 32] {
    let raw = n.to_bytes_be();
    let mut out = [0u8; 32];
    let take = raw.len().min(32);
    out[32 - take..].copy_from_slice(&raw[raw.len() - take..]);
    out
}

pub fn sm3_hash(data: &[u8]) -> [u8; 32] {
    let mut h = Sm3::new();
    h.update(data);
    let d = h.finalize();
    let mut out = [0u8; 32];
    out.copy_from_slice(&d);
    out
}

fn kdf(z: &[u8], klen: usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(klen + 32);
    let mut ct = 1u32;
    while out.len() < klen {
        let mut h = Sm3::new();
        h.update(z);
        h.update(ct.to_be_bytes());
        out.extend_from_slice(&h.finalize());
        ct += 1;
    }
    out.truncate(klen);
    out
}

fn parse_public_key_bytes(raw_key: &str) -> Result<Vec<u8>, AppError> {
    let s = raw_key.trim();
    if let Ok(bytes) = hex::decode(s) {
        if bytes.len() == 64 || bytes.len() == 65 {
            return Ok(bytes);
        }
    }
    if let Ok(bytes) = B64.decode(s) {
        if bytes.len() == 64 || bytes.len() == 65 {
            return Ok(bytes);
        }
    }
    Err(AppError::service("无法解码统一认证 SM2 公钥。"))
}

/// Encrypt plaintext using SM2 (`0x04 || x1 || y1 || C2 || C3`) as required by SCU IDaaS.
pub fn encrypt_sm2_c1c2c3(pub_key_bytes: &[u8], plaintext: &[u8]) -> Result<Vec<u8>, AppError> {
    let c = curve();
    let coords = if pub_key_bytes.len() == 65 && pub_key_bytes[0] == 0x04 {
        &pub_key_bytes[1..]
    } else if pub_key_bytes.len() == 64 {
        pub_key_bytes
    } else {
        return Err(AppError::service("SM2 公钥长度无效。"));
    };

    let q = Point {
        x: BigUint::from_bytes_be(&coords[..32]),
        y: BigUint::from_bytes_be(&coords[32..]),
    };
    if !on_curve(&q, c) {
        return Err(AppError::service("SM2 公钥不在 sm2p256v1 曲线上。"));
    }

    let g = Point {
        x: c.gx.clone(),
        y: c.gy.clone(),
    };
    let n_minus_2 = &c.n - BigUint::from(2u32);

    loop {
        let mut rnd = [0u8; 32];
        rand::rngs::OsRng.fill_bytes(&mut rnd);
        let k = (BigUint::from_bytes_be(&rnd) % &n_minus_2) + BigUint::one();
        let Some(c1) = scalar_mul(&k, &g, c) else {
            continue;
        };
        let Some(s) = scalar_mul(&k, &q, c) else {
            continue;
        };
        let x2 = to_32_be(&s.x);
        let y2 = to_32_be(&s.y);
        let mut z = Vec::with_capacity(64);
        z.extend_from_slice(&x2);
        z.extend_from_slice(&y2);
        let t = kdf(&z, plaintext.len());
        if t.iter().all(|b| *b == 0) {
            continue;
        }
        let c2: Vec<u8> = plaintext.iter().zip(t.iter()).map(|(m, mask)| m ^ mask).collect();
        let mut c3_in = Vec::with_capacity(64 + plaintext.len());
        c3_in.extend_from_slice(&x2);
        c3_in.extend_from_slice(plaintext);
        c3_in.extend_from_slice(&y2);
        let c3 = sm3_hash(&c3_in);

        let mut out = Vec::with_capacity(1 + 64 + c2.len() + 32);
        out.push(0x04);
        out.extend_from_slice(&to_32_be(&c1.x));
        out.extend_from_slice(&to_32_be(&c1.y));
        out.extend_from_slice(&c2);
        out.extend_from_slice(&c3);
        return Ok(out);
    }
}

pub fn encrypt_password_b64(public_key: &str, password: &str) -> Result<String, AppError> {
    let key_bytes = parse_public_key_bytes(public_key)?;
    let ct = encrypt_sm2_c1c2c3(&key_bytes, password.as_bytes())?;
    Ok(B64.encode(ct))
}
