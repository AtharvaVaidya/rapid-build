//! Stable binary property lists for bundle metadata. Keys are sorted; repeated
//! scalar values share a reference. Nested collections always have their own identity.
use super::*;

enum Item {
    Scalar(Vec<u8>),
    Group(u8, Vec<usize>),
}
#[derive(Default)]
struct Table {
    items: Vec<Item>,
    ids: std::collections::HashMap<Vec<u8>, usize>,
}
fn width(n: usize) -> usize {
    match n {
        0..=255 => 1,
        256..=65535 => 2,
        65536..=4294967295 => 4,
        _ => 8,
    }
}
fn put(v: &mut Vec<u8>, number: usize, n: usize) {
    v.extend_from_slice(&number.to_be_bytes()[8 - n..]);
}
fn number(v: &mut Vec<u8>, x: usize) {
    let n = width(x);
    v.push(0x10 | n.ilog2() as u8);
    put(v, x, n)
}
fn head(v: &mut Vec<u8>, kind: u8, n: usize) {
    if n < 15 {
        v.push(kind | n as u8)
    } else {
        v.push(kind | 15);
        number(v, n)
    }
}
impl Table {
    fn add(&mut self, v: &Value) -> Result<usize> {
        let id = self.items.len();
        if v.is_array() || v.is_object() {
            self.items.push(Item::Group(0, vec![]));
            let mut refs = vec![];
            let tag = if let Value::Object(m) = v {
                let mut keys = m.keys().collect::<Vec<_>>();
                keys.sort_unstable();
                for k in &keys {
                    refs.push(self.add(&Value::String((*k).clone()))?);
                }
                for k in keys {
                    refs.push(self.add(&m[k])?);
                }
                0xd0
            } else {
                for elem in v.list()? {
                    refs.push(self.add(elem)?)
                }
                0xa0
            };
            self.items[id] = Item::Group(tag, refs);
            return Ok(id);
        }
        let mut body = vec![];
        match v {
            Value::Bool(b) => body.push(if *b { 9 } else { 8 }),
            Value::String(s) if s.is_ascii() => {
                head(&mut body, 0x50, s.len());
                body.extend_from_slice(s.as_bytes());
            }
            Value::String(s) => {
                head(&mut body, 0x60, s.encode_utf16().count());
                for c in s.encode_utf16() {
                    body.extend_from_slice(&c.to_be_bytes());
                }
            }
            Value::Number(n) if n.is_i64() => number(&mut body, n.as_i64().unwrap() as usize),
            Value::Number(n) if n.is_f64() => {
                body.push(0x23);
                body.extend_from_slice(&n.as_f64().unwrap().to_be_bytes());
            }
            _ => fail!("Unsupported property-list value"),
        }
        if let Some(i) = self.ids.get(&body) {
            return Ok(*i);
        }
        self.ids.insert(body.clone(), id);
        self.items.push(Item::Scalar(body));
        Ok(id)
    }
    fn finish(self) -> Vec<u8> {
        let count = self.items.len();
        let size = width(count);
        let mut out = b"bplist00".to_vec();
        let mut offsets = Vec::with_capacity(count);
        for item in self.items {
            offsets.push(out.len());
            match item {
                Item::Scalar(bytes) => out.extend_from_slice(&bytes),
                Item::Group(tag, refs) => {
                    head(
                        &mut out,
                        tag,
                        if tag == 0xd0 {
                            refs.len() / 2
                        } else {
                            refs.len()
                        },
                    );
                    for i in refs {
                        put(&mut out, i, size)
                    }
                }
            }
        }
        let start = out.len();
        let width = width(start);
        for offset in offsets {
            put(&mut out, offset, width)
        }
        out.extend_from_slice(&[0, 0, 0, 0, 0, 0, width as u8, size as u8]);
        for n in [count, 0, start] {
            put(&mut out, n, 8)
        }
        out
    }
}
pub fn encode(v: &Value) -> Result<Vec<u8>> {
    let mut t = Table::default();
    t.add(v)?;
    Ok(t.finish())
}
pub fn store(folder: &Path, v: &Value) -> Result<()> {
    write(&folder.join("Info.plist"), encode(v)?)
}

pub fn modes(path: &Path) -> Result<()> {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    let m = path.symlink_metadata()?;
    if m.is_dir() {
        for p in listing(path)? {
            modes(&p)?
        }
    } else {
        require!(
            m.is_file() && m.nlink() == 1,
            "Invalid bundled file: {}",
            path.display()
        )
    }
    let wanted = if m.is_dir() || m.mode() & 0o111 != 0 {
        0o755
    } else {
        0o644
    };
    if m.mode() & 0o7777 != wanted {
        fs::set_permissions(path, fs::Permissions::from_mode(wanted))?
    }
    Ok(())
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stable_encoding_and_roundtrip() {
        let a = json!({"b":[3,false,-1,0,1,256,3.125,true,["🛠️","text","text"]],"a":{"long":"a".repeat(320)}});
        let b = json!({"a":a["a"],"b":a["b"]});
        let path = file::unique(&env::temp_dir(), "info");
        let encoded = encode(&a).unwrap();
        assert_eq!(encoded, encode(&b).unwrap());
        write(&path, &encoded).unwrap();
        let actual = plist(&path);
        fs::remove_file(path).unwrap();
        assert_eq!(a, actual.unwrap());
    }
}
