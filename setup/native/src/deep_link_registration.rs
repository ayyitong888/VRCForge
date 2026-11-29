use std::path::Path;

pub const DEEP_LINK_KEY: &str = r"Software\Classes\vrcforge";

pub fn deep_link_command(directory: &Path) -> String {
    format!("\"{}\" \"%1\"", directory.join("VRCForge.exe").display())
}

pub fn should_register_deep_link(
    root_exists: bool,
    existing_command: Option<&str>,
    expected: &str,
) -> bool {
    !root_exists || existing_command == Some(expected)
}

#[cfg(test)]
mod tests {
    use super::{deep_link_command, should_register_deep_link, DEEP_LINK_KEY};
    use std::path::Path;

    #[test]
    fn protocol_command_quotes_executable_and_complete_uri_argument() {
        assert_eq!(
            deep_link_command(Path::new(r"C:\Program Files\VRCForge")),
            r#""C:\Program Files\VRCForge\VRCForge.exe" "%1""#
        );
    }

    #[test]
    fn registration_only_claims_an_absent_or_exactly_owned_protocol() {
        let expected = r#""C:\VRCForge\VRCForge.exe" "%1""#;
        assert!(should_register_deep_link(false, None, expected));
        assert!(should_register_deep_link(true, Some(expected), expected));
        assert!(!should_register_deep_link(
            true,
            Some(r#""C:\Other\app.exe" "%1""#),
            expected
        ));
        assert!(!should_register_deep_link(true, None, expected));
        assert_eq!(DEEP_LINK_KEY, r"Software\Classes\vrcforge");
    }
}
