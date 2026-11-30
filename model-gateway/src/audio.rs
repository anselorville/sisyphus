/// Minimal zero-dependency PCM16LE WAV parsing, encoding, and linear resampling.

pub struct DecodedWav {
    pub sample_rate: u32,
    pub channels: u16,
    pub pcm: Vec<u8>,
}

pub fn parse_wav_pcm16(bytes: &[u8]) -> Result<DecodedWav, String> {
    if bytes.len() < 44 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err("invalid WAV header".to_string());
    }
    let mut offset = 12;
    let mut sample_rate = 0u32;
    let mut channels = 0u16;
    let mut bits_per_sample = 0u16;
    let mut data: Option<&[u8]> = None;

    while offset + 8 <= bytes.len() {
        let chunk_id = &bytes[offset..offset + 4];
        let chunk_size = u32::from_le_bytes([
            bytes[offset + 4],
            bytes[offset + 5],
            bytes[offset + 6],
            bytes[offset + 7],
        ]) as usize;
        offset += 8;
        if offset + chunk_size > bytes.len() {
            break;
        }
        let payload = &bytes[offset..offset + chunk_size];
        if chunk_id == b"fmt " && chunk_size >= 16 {
            let audio_format = u16::from_le_bytes([payload[0], payload[1]]);
            if audio_format != 1 {
                return Err(format!("unsupported WAV format code {audio_format}"));
            }
            channels = u16::from_le_bytes([payload[2], payload[3]]);
            sample_rate = u32::from_le_bytes([payload[4], payload[5], payload[6], payload[7]]);
            bits_per_sample = u16::from_le_bytes([payload[14], payload[15]]);
        } else if chunk_id == b"data" {
            data = Some(payload);
            break;
        }
        offset += chunk_size + (chunk_size % 2);
    }

    if bits_per_sample != 16 {
        return Err(format!("expected 16-bit PCM WAV, got {bits_per_sample}-bit"));
    }
    let pcm = data.ok_or_else(|| "WAV missing data chunk".to_string())?;
    if sample_rate == 0 || channels == 0 {
        return Err("WAV missing fmt chunk".to_string());
    }
    Ok(DecodedWav {
        sample_rate,
        channels,
        pcm: pcm.to_vec(),
    })
}

#[cfg(test)]
pub fn encode_wav_pcm16(pcm: &[u8], sample_rate: u32, channels: u16) -> Vec<u8> {
    let data_len = pcm.len() as u32;
    let byte_rate = sample_rate * (channels as u32) * 2;
    let block_align = channels * 2;
    let mut out = Vec::with_capacity(44 + pcm.len());
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + data_len).to_le_bytes());
    out.extend_from_slice(b"WAVE");
    out.extend_from_slice(b"fmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&channels.to_le_bytes());
    out.extend_from_slice(&sample_rate.to_le_bytes());
    out.extend_from_slice(&byte_rate.to_le_bytes());
    out.extend_from_slice(&block_align.to_le_bytes());
    out.extend_from_slice(&16u16.to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&data_len.to_le_bytes());
    out.extend_from_slice(pcm);
    out
}

pub fn downmix_and_resample_pcm16(
    pcm: &[u8],
    src_rate: u32,
    src_channels: u16,
    dst_rate: u32,
) -> Vec<u8> {
    if pcm.is_empty() || src_rate == 0 || src_channels == 0 {
        return Vec::new();
    }
    if src_rate == dst_rate && src_channels == 1 {
        return pcm.to_vec();
    }
    let ch = src_channels as usize;
    let frame_count = pcm.len() / (2 * ch);
    if frame_count == 0 {
        return Vec::new();
    }
    let mut mono = Vec::with_capacity(frame_count);
    for i in 0..frame_count {
        let mut sum: i32 = 0;
        for c in 0..ch {
            let off = (i * ch + c) * 2;
            let s = i16::from_le_bytes([pcm[off], pcm[off + 1]]);
            sum += s as i32;
        }
        mono.push((sum / ch as i32) as i16);
    }
    if src_rate == dst_rate {
        let mut out = Vec::with_capacity(mono.len() * 2);
        for s in mono {
            out.extend_from_slice(&s.to_le_bytes());
        }
        return out;
    }

    let out_len = ((frame_count as u64 * dst_rate as u64) / src_rate as u64).max(1) as usize;
    let mut out = Vec::with_capacity(out_len * 2);
    let ratio = src_rate as f64 / dst_rate as f64;
    for i in 0..out_len {
        let pos = (i as f64) * ratio;
        let idx = (pos.floor() as usize).min(frame_count - 1);
        let frac = pos - idx as f64;
        let s0 = mono[idx] as f64;
        let s1 = mono[(idx + 1).min(frame_count - 1)] as f64;
        let sample = (s0 + (s1 - s0) * frac).round().clamp(-32768.0, 32767.0) as i16;
        out.extend_from_slice(&sample.to_le_bytes());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_wav_and_resample() {
        let pcm: Vec<u8> = (0..160)
            .flat_map(|i| ((i * 100) as i16).to_le_bytes())
            .collect();
        let wav = encode_wav_pcm16(&pcm, 16000, 1);
        let decoded = parse_wav_pcm16(&wav).expect("valid wav");
        assert_eq!(decoded.sample_rate, 16000);
        assert_eq!(decoded.channels, 1);
        assert_eq!(decoded.pcm, pcm);

        let up = downmix_and_resample_pcm16(&decoded.pcm, 16000, 1, 24000);
        assert_eq!(up.len(), 240 * 2);
    }
}
