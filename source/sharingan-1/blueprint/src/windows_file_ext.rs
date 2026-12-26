use std::fs::File;
use std::io;
use std::os::windows::fs::FileExt as WindowsFileExt;

pub(crate) trait FileExt {
    fn read_exact_at(&self, output: &mut [u8], offset: u64) -> io::Result<()>;
    fn write_all_at(&self, input: &[u8], offset: u64) -> io::Result<()>;
}

impl FileExt for File {
    fn read_exact_at(&self, mut output: &mut [u8], mut offset: u64) -> io::Result<()> {
        while !output.is_empty() {
            match self.seek_read(output, offset) {
                Ok(0) => return Err(io::ErrorKind::UnexpectedEof.into()),
                Ok(bytes) => {
                    output = &mut output[bytes..];
                    offset += bytes as u64;
                }
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }

    fn write_all_at(&self, mut input: &[u8], mut offset: u64) -> io::Result<()> {
        while !input.is_empty() {
            match self.seek_write(input, offset) {
                Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
                Ok(bytes) => {
                    input = &input[bytes..];
                    offset += bytes as u64;
                }
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }
}
